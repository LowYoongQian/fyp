import { TextInput } from '../../components/LimitedTextField';
import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { apiService, type AnswerScope, type AnswerTable } from '../../services/api';
import { ArrowDown, ArrowUp, BookOpen, MessageSquareCode, Send, Sparkles, UserRound, UsersRound } from 'lucide-react';
import { AnimatePresence, motion } from 'motion/react';
import { ThinkingTrace } from '../../components/loading-ui/thinking-trace';
import { InfinityLoop } from '../../components/loading-ui/infinity';
import { ChatWorkspace, type ChatTab } from '../../components/ChatWorkspace';
import { CHAT_STARTERS, rankChatSuggestions } from '../../utils/chatSuggestions';
import { useAuth } from '../../context/AuthContext';
import { AccountAvatar } from '../../components/AccountAvatar';

interface ChatMessage {
  id: string;
  sender: 'user' | 'system';
  text: string;
  success?: boolean;
  /** What the server did for this answer and how long it took; only for answers received in this visit (never stored). */
  steps?: string[];
  seconds?: number;
  /** The server's structured result (rows already limited to the caller's scope) and what it covered. */
  table?: AnswerTable | null;
  scope?: AnswerScope | null;
}

interface ChatRequestError {
  response?: { data?: { detail?: string }; headers?: Record<string, string> };
  message?: string;
  requestId?: string;
}

const PERCENT_COLUMNS = new Set(['rate', 'average', 'lowest', 'highest', 'attendance']);

const formatCell = (key: string, value: string | number | null) => {
  if (value === null || value === undefined || value === '') return PERCENT_COLUMNS.has(key) ? 'N/A' : '—';
  return PERCENT_COLUMNS.has(key) && typeof value === 'number' ? `${value.toFixed(1)}%` : String(value);
};

/** A plain, sortable table of the rows the server returned. Sorting only reorders what is shown; it never asks for more data. */
const AnswerTableView: React.FC<{ table: AnswerTable; scope?: AnswerScope | null }> = ({ table, scope }) => {
  const [sort, setSort] = useState<{ column: number; descending: boolean } | null>(null);
  const rows = useMemo(() => {
    if (!sort) return table.rows;
    const direction = sort.descending ? -1 : 1;
    return [...table.rows].sort((a, b) => {
      const x = a[sort.column], y = b[sort.column];
      if (x === null || x === undefined) return 1;   // N/A always last
      if (y === null || y === undefined) return -1;
      return (typeof x === 'number' && typeof y === 'number' ? x - y : String(x).localeCompare(String(y))) * direction;
    });
  }, [table.rows, sort]);
  return (
    <div className="space-y-2" data-answer-table>
      <div className="max-h-[28rem] overflow-auto rounded-xl border border-slate-200">
        <table className="w-full border-collapse text-left text-[11px]">
          <thead className="sticky top-0 bg-slate-50 text-slate-500">
            <tr>{table.columns.map((column, index) => {
              const active = sort?.column === index;
              return (
                <th key={column.key} scope="col" aria-sort={active ? (sort.descending ? 'descending' : 'ascending') : 'none'} className="px-3 py-2 font-semibold">
                  <button type="button" className="inline-flex items-center gap-1 hover:text-brand-blue"
                    onClick={() => setSort(active ? { column: index, descending: !sort.descending } : { column: index, descending: false })}>
                    {column.label}
                    {active && (sort.descending ? <ArrowDown className="h-3 w-3" /> : <ArrowUp className="h-3 w-3" />)}
                  </button>
                </th>
              );
            })}</tr>
          </thead>
          <tbody>
            {rows.map((row, rowIndex) => (
              <tr key={rowIndex} className="border-t border-slate-100">
                {row.map((value, index) => {
                  const key = table.columns[index]?.key ?? '';
                  const tone = PERCENT_COLUMNS.has(key) && typeof value === 'number' ? (value >= 80 ? 'text-emerald-700' : 'text-rose-600') : 'text-slate-700';
                  return <td key={index} className={`px-3 py-2 tabular-nums ${tone}`}>{formatCell(key, value)}</td>;
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="text-[10px] font-medium text-slate-400">
        {table.truncated ? `Showing ${table.rows.length} of ${table.total} rows. Ask a narrower question to see the rest.` : `${table.total} row${table.total === 1 ? '' : 's'}.`}
        {scope && ` Scope: ${[scope.semester, scope.courses.join(', '), scope.groups.join(', ')].filter(Boolean).join(' · ')}.`}
      </p>
    </div>
  );
};

interface DisplayRecord {
  index: string;
  name: string;
  code?: string;
  details: string[];
}

type AssistantPresentation =
  | { type: 'records'; heading: string; records: DisplayRecord[]; footer?: string }
  | { type: 'attendance'; name: string; code: string; courses: Array<{ code: string; rate: string }> };

const parseAssistantPresentation = (text: string): AssistantPresentation | null => {
  const lines = text.split('\n').map((line) => line.trim()).filter(Boolean);
  const attendanceHeader = lines[0]?.match(/^(.+?)\s+\(([^)]+)\)\s+attendance:$/i);
  if (attendanceHeader) {
    const courses = lines.slice(1).map((line) => {
      const match = line.match(/^([A-Z]{2,6}\d{3,5}):\s*(\d+(?:\.\d+)?%)$/i);
      return match ? { code: match[1].toUpperCase(), rate: match[2] } : null;
    }).filter((course): course is { code: string; rate: string } => course !== null);
    if (courses.length) {
      return { type: 'attendance', name: attendanceHeader[1], code: attendanceHeader[2], courses };
    }
  }

  const firstRecord = lines.findIndex((line) => /^\d+\.\s+/.test(line));
  if (firstRecord < 0) return null;
  const recordLines = lines.slice(firstRecord).filter((line) => /^\d+\.\s+/.test(line));
  if (!recordLines.length) return null;

  const records = recordLines.map((line): DisplayRecord => {
    const numbered = line.match(/^(\d+)\.\s+(.+)$/);
    const body = numbered?.[2] ?? line;
    const student = body.match(/^(.+?)\s+\(([^)]+)\)\s+[—-]\s+(.+)$/);
    if (student) {
      return {
        index: numbered?.[1] ?? '',
        name: student[1],
        code: student[2],
        details: student[3].split('·').map((part) => part.trim()).filter(Boolean),
      };
    }
    const [name, ...details] = body.split(/\s+[—-]\s+/);
    return {
      index: numbered?.[1] ?? '',
      name,
      details: details.join(' — ').split('·').map((part) => part.trim()).filter(Boolean),
    };
  });
  const footer = lines.slice(firstRecord + recordLines.length).find((line) => !/^\d+\.\s+/.test(line));
  return { type: 'records', heading: lines.slice(0, firstRecord).join(' '), records, footer };
};

const rateTone = (value: string) => {
  const rate = Number.parseFloat(value);
  if (!Number.isFinite(rate)) return 'border-slate-200 bg-white text-slate-600';
  return rate >= 80
    ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
    : 'border-rose-200 bg-rose-50 text-rose-600';
};

const AssistantMessageContent: React.FC<{ text: string; presentation: AssistantPresentation | null; table?: AnswerTable | null; scope?: AnswerScope | null }> = ({ text, presentation, table, scope }) => {
  if (table?.columns.length) {
    // The text repeats the rows for text-only readers; with a table, show its summary line and any note after the list.
    const parts = text.split('\n\n');
    const notes = parts.slice(1).filter(part => !/^\d+\.\s/.test(part));
    return (
      <div className="space-y-3">
        <p className="whitespace-pre-wrap font-semibold text-slate-800">{parts[0]}</p>
        <AnswerTableView table={table} scope={scope} />
        {notes.map(note => <p key={note} className="whitespace-pre-wrap text-slate-600">{note}</p>)}
      </div>
    );
  }
  if (!presentation) return <p className="whitespace-pre-wrap">{text}</p>;

  if (presentation.type === 'attendance') {
    return (
      <div className="space-y-3">
        <div className="flex items-center gap-3 border-b border-slate-100 pb-3">
          <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-brand-blue-light text-brand-blue">
            <UserRound className="h-4 w-4" />
          </span>
          <div className="min-w-0">
            <p className="truncate text-sm font-bold text-slate-800">{presentation.name}</p>
            <p className="mt-0.5 font-mono text-[10px] font-semibold text-slate-400">{presentation.code}</p>
          </div>
        </div>
        <div className="grid gap-2 sm:grid-cols-2">
          {presentation.courses.map((course) => (
            <div key={course.code} className="flex items-center justify-between gap-4 rounded-xl border border-slate-200 bg-slate-50/80 px-3 py-2.5">
              <span className="flex items-center gap-2 font-semibold text-slate-700">
                <BookOpen className="h-3.5 w-3.5 text-brand-blue" />
                {course.code}
              </span>
              <span className={`rounded-full border px-2.5 py-1 text-[11px] font-bold tabular-nums ${rateTone(course.rate)}`}>
                {course.rate}
              </span>
            </div>
          ))}
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-3">
      <div className="flex items-start justify-between gap-3 border-b border-slate-100 pb-3">
        <div className="flex min-w-0 items-center gap-2.5">
          <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-brand-blue-light text-brand-blue">
            <UsersRound className="h-4 w-4" />
          </span>
          <p className="text-sm font-bold leading-snug text-slate-800">{presentation.heading}</p>
        </div>
        <span className="shrink-0 rounded-full bg-slate-100 px-2.5 py-1 text-[10px] font-bold text-slate-500">
          {presentation.records.length} records
        </span>
      </div>
      <div className="max-h-[28rem] space-y-2 overflow-y-auto pr-1">
        {presentation.records.map((record) => (
          <div key={`${record.index}-${record.code ?? record.name}`} className="flex items-center gap-3 rounded-xl border border-slate-200 bg-slate-50/70 px-3 py-2.5 transition-colors hover:border-brand-blue/25 hover:bg-brand-blue-light/30">
            <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-white text-[10px] font-bold text-slate-400 shadow-sm">
              {record.index}
            </span>
            <div className="min-w-0 flex-1">
              <p className="truncate text-xs font-bold text-slate-800">{record.name}</p>
              {record.code && <p className="mt-0.5 font-mono text-[10px] font-semibold text-slate-400">{record.code}</p>}
            </div>
            <div className="flex max-w-[48%] flex-wrap justify-end gap-1.5">
              {record.details.map((detail) => (
                <span
                  key={detail}
                  className={`rounded-full border px-2 py-1 text-[10px] font-semibold ${detail.includes('%') ? rateTone(detail) : 'border-blue-100 bg-blue-50 text-blue-700'}`}
                >
                  {detail}
                </span>
              ))}
            </div>
          </div>
        ))}
      </div>
      {presentation.footer && <p className="text-[10px] font-medium text-slate-400">{presentation.footer}</p>}
    </div>
  );
};

/** The "Thought for" clock. Read only when a question is sent and when its answer arrives, never while rendering. */
const clockSeconds = () => performance.now() / 1000;

const WELCOME_TEXT ="Hello! I can help with attendance, students, courses, sessions, timetables, analytics, and at-risk students.";
const prefersReducedMotion = () => typeof window !== 'undefined' && !!window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;

/** Short "assistant is typing" cue shown before a brand-new chat's greeting; a static status when motion is reduced. */
const TypingIndicator: React.FC = () => (
  <div className="flex items-center gap-3 mr-auto text-left" role="status" aria-label="Assistant is typing">
    <div className="h-8 w-8 rounded-full shrink-0 flex items-center justify-center border border-brand-blue/10 bg-brand-blue-light text-brand-blue font-sans font-bold text-[10px]">AI</div>
    <div className="flex items-center gap-1.5 rounded-2xl rounded-tl-none border border-slate-100 bg-white px-4 py-3.5 shadow-sm" aria-hidden="true">
      <span className="chat-typing-dot h-1.5 w-1.5 rounded-full bg-brand-blue" /><span className="chat-typing-dot h-1.5 w-1.5 rounded-full bg-brand-blue" /><span className="chat-typing-dot h-1.5 w-1.5 rounded-full bg-brand-blue" />
    </div>
  </div>
);

/** Progressive greeting. This is a display effect, not streaming: the full text is already known and is exposed to assistive technology once, not per character. */
const GreetingText: React.FC<{ text: string; onDone: () => void }> = ({ text, onDone }) => {
  const [shown, setShown] = useState(0);
  useEffect(() => {
    const timer = window.setInterval(() => setShown(count => Math.min(text.length, count + 3)), 28);
    return () => window.clearInterval(timer);
  }, [text]);
  useEffect(() => { if (shown >= text.length) onDone(); }, [shown, text.length, onDone]);
  return <><span aria-hidden="true">{text.slice(0, shown)}</span><span className="sr-only">{text}</span></>;
};

const ChatThread: React.FC<{ tab: ChatTab; active: boolean;
  update: (title: string, sessionId?: string) => void }> = ({ tab, active, update }) => {
  const { user } = useAuth();
  // A saved chat restores its own messages and never shows the greeting; only a genuinely new chat gets it, once.
  const restoring = !tab.temporary && !!(tab.restoreLatest || tab.sessionId);
  const [messages, setMessages] = useState<ChatMessage[]>(() => restoring ? [] : [{ id: 'welcome', sender: 'system', text: WELCOME_TEXT }]);
  const [greeting, setGreeting] = useState<'none' | 'typing' | 'writing' | 'done'>(() => restoring ? 'none' : prefersReducedMotion() ? 'done' : 'typing');
  const finishGreeting = useCallback(() => setGreeting('done'), []);
  const [input, setInput] = useState('');
  const [sending, setSending] = useState(false);
  const [liveSteps, setLiveSteps] = useState<string[]>([]);
  const [sessionId, setSessionId] = useState<string>(tab.sessionId || '');
  const [historyLoading, setHistoryLoading] = useState(restoring);
  const [historyError, setHistoryError] = useState(false);
  const [historyAttempt, setHistoryAttempt] = useState(0);
  // null: no follow-up state yet (a new chat, or an older saved chat), which shows the starters. A list, even an empty one, is what the
  // last answer showed, so an intentionally empty state is never replaced by the starters.
  const [followUps, setFollowUps] = useState<string[] | null>(null);
  const requestRef = useRef<AbortController | null>(null);
  const sendingRef = useRef(false);
  const mountedRef = useRef(false);
  const titleRef = useRef(tab.title);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [hasOlderMessages, setHasOlderMessages] = useState(false);
  const [historyCursor, setHistoryCursor] = useState<string>();
  const messagePaneRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  // Scroll model: this pane scrolls itself (never the page around it). `stick` means the reader is at the bottom, so new content is followed;
  // a reader who moved up, by wheel, touch or scrollbar, is never pulled back, and only such a reader can start loading older messages.
  const stickRef = useRef(true);
  const readerMovedRef = useRef(false);
  const lastFollowedIdRef = useRef<string | undefined>(undefined);
  const prependRef = useRef<{ height: number; top: number } | null>(null);
  const loadingOlderRef = useRef(false);
  const messageIdRef = useRef(0);

  // Only this thread's own questions steer its chips, so no other chat, tab or temporary conversation can influence them.
  const questions = useMemo(() => messages.filter(message => message.sender === 'user').map(message => message.text), [messages]);
  const quickPrompts = useMemo(() => followUps ? rankChatSuggestions(followUps, questions) : [], [followUps, questions]);
  const starters = useMemo(() => followUps === null ? rankChatSuggestions(CHAT_STARTERS, questions) : [], [followUps, questions]);
  const chips = followUps === null ? starters : quickPrompts;
  const newestMessageId = messages[messages.length - 1]?.id;

  const toBottom = useCallback(() => {
    const pane = messagePaneRef.current;
    if (!pane || !pane.clientHeight) return;   // a hidden tab has no height and must not scroll anything
    stickRef.current = true;
    readerMovedRef.current = false;
    pane.scrollTop = pane.scrollHeight;
  }, []);

  // After the restored or new content is laid out: follow it at the bottom, and always show what the reader just sent.
  useLayoutEffect(() => {
    if (!active || historyLoading) return;
    const appended = lastFollowedIdRef.current !== newestMessageId;
    lastFollowedIdRef.current = newestMessageId;
    const sentByReader = appended && messages[messages.length - 1]?.sender === 'user';
    if (stickRef.current || sentByReader) toBottom();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [newestMessageId, sending, historyLoading, active, toBottom]);

  // Content that grows after layout (rich cards, late images) or a pane that resizes keeps a bottom-reader at the bottom.
  useEffect(() => {
    const pane = messagePaneRef.current, content = contentRef.current;
    if (!pane || !content) return;
    const follow = () => { if (stickRef.current && pane.clientHeight) pane.scrollTop = pane.scrollHeight; };
    const observer = new ResizeObserver(follow);
    observer.observe(pane);
    observer.observe(content);
    return () => observer.disconnect();
  }, []);

  // Older messages arrive above the reader: keep the message they were looking at where it was.
  useLayoutEffect(() => {
    const pane = messagePaneRef.current, anchor = prependRef.current;
    if (!pane || !anchor) return;
    prependRef.current = null;
    pane.scrollTop = anchor.top + pane.scrollHeight - anchor.height;
  }, [messages]);

  useEffect(() => {
    if (greeting !== 'typing') return;
    const timer = window.setTimeout(() => setGreeting('writing'), 900);
    return () => window.clearTimeout(timer);
  }, [greeting]);

  useEffect(() => {
    let cancelled = false;
    if (tab.temporary || (!tab.restoreLatest && !tab.sessionId)) return;
    apiService.getNaturalHistory({ limit: 30, sessionId: tab.sessionId }).then((history) => {
      if (cancelled) return;
      if (history.session_id) {
        if (tab.restoreLatest) titleRef.current = history.messages.find(message => message.role === 'user')?.content || tab.title;
        setSessionId(history.session_id); update(titleRef.current, history.session_id);
      }
      if (Array.isArray(history.suggestions)) setFollowUps(history.suggestions);
      setHasOlderMessages(history.has_more);
      setHistoryCursor(history.next_cursor || undefined);
      if (history.messages.length) {
        const restored: ChatMessage[] = history.messages.map((message) => ({
          id: message.id,
          sender: message.role === 'user' ? 'user' : 'system',
          text: message.content,
          table: message.payload?.table, scope: message.payload?.scope,
        }));
        setMessages((current) => (current.length === 0 ? restored : current));
      } else {
        // An existing target with no saved messages is, in effect, a new chat: greet it once.
        setMessages((current) => (current.length === 0 ? [{ id: 'welcome', sender: 'system', text: WELCOME_TEXT }] : current));
        setGreeting(prefersReducedMotion() ? 'done' : 'typing');
      }
    }).catch((error) => {
      console.error('Chat history could not be loaded.', error);
      if (!cancelled) setHistoryError(true);
    }).finally(() => {
      if (!cancelled) setHistoryLoading(false);
    });
    return () => {
      cancelled = true;
    };
    // A tab's initial history target never changes; replies update its saved ID independently.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [historyAttempt]);

  const loadOlderMessages = useCallback(async () => {
    if (loadingOlderRef.current || !hasOlderMessages || !historyCursor || !sessionId) return;
    const pane = messagePaneRef.current;
    loadingOlderRef.current = true;
    setLoadingOlder(true);
    try {
      const history = await apiService.getNaturalHistory({
        before: historyCursor,
        sessionId,
        limit: 30,
      });
      if (!mountedRef.current) return;
      const older: ChatMessage[] = history.messages.map((message) => ({
        id: message.id,
        sender: message.role === 'user' ? 'user' : 'system',
        text: message.content,
        table: message.payload?.table, scope: message.payload?.scope,
      }));
      stickRef.current = false;
      if (pane) prependRef.current = { height: pane.scrollHeight, top: pane.scrollTop };
      setMessages((current) => {
        const knownIds = new Set(current.map((message) => message.id));
        return [...older.filter((message) => !knownIds.has(message.id)), ...current];
      });
      setHasOlderMessages(history.has_more);
      setHistoryCursor(history.next_cursor || undefined);
    } catch (error) {
      console.error('Older chat messages could not be loaded.', error);
    } finally {
      loadingOlderRef.current = false;
      if (mountedRef.current) setLoadingOlder(false);
    }
  }, [hasOlderMessages, historyCursor, sessionId]);

  const handleMessageScroll = () => {
    const pane = messagePaneRef.current;
    if (!pane || !pane.clientHeight) return;
    if (pane.scrollHeight - pane.clientHeight - pane.scrollTop <= 48) stickRef.current = true;
    else if (readerMovedRef.current) stickRef.current = false;
    // Only a reader who scrolled up there asks for older messages; the app's own scrolling never does.
    if (readerMovedRef.current && !stickRef.current && pane.scrollTop <= 80) void loadOlderMessages();
  };
  const markReaderMoved = () => { readerMovedRef.current = true; };

  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; requestRef.current?.abort(); };
  }, []);

  const handleSend = async (questionText: string) => {
    if (!questionText.trim() || sendingRef.current || historyLoading || historyError) return;
    sendingRef.current = true;
    setGreeting('done');
    const controller = new AbortController();
    requestRef.current = controller;
    if (!messages.some(message => message.sender === 'user')) titleRef.current = questionText.trim();
    update(titleRef.current, sessionId || undefined);
    setSending(true);
    setLiveSteps([]);
    const startedAt = clockSeconds();

    // Add user message
    messageIdRef.current += 1;
    const userMsg: ChatMessage = {
      id: `message-${messageIdRef.current}`,
      sender: 'user',
      text: questionText
    };
    setMessages(prev => [...prev, userMsg]);
    setInput('');

    try {
      const response = await apiService.queryNatural(questionText, tab.temporary ? undefined : sessionId || undefined, {
        temporary: tab.temporary, signal: controller.signal,
        onStep: (step) => { if (mountedRef.current && !controller.signal.aborted) setLiveSteps(current => [...current, step]); },
      });
      if (!mountedRef.current || controller.signal.aborted) return;
      if (response.session_id) { setSessionId(response.session_id); update(titleRef.current, response.session_id); }
      setFollowUps(response.suggestions || []);
      messageIdRef.current += 1;
      const systemMsg: ChatMessage = {
        id: `message-${messageIdRef.current}`,
        sender: 'system',
        // A failed answer (planner outage, usage limit) is never saved, so its trace reference is shown now or never.
        text: response.answer + (response.success === false && response.request_id ? ` (Reference: ${response.request_id.slice(0, 8)})` : ''),
        success: response.success,
        steps: response.steps,
        seconds: clockSeconds() - startedAt,
        table: response.table, scope: response.scope,
      };
      setMessages(prev => [...prev, systemMsg]);
    } catch (err: unknown) {
      if (!mountedRef.current || controller.signal.aborted) return;
      console.error(err);
      const requestError = err as ChatRequestError;
      const reference = requestError.requestId || requestError.response?.headers?.['x-request-id'];
      const errDetail = (requestError.response?.data?.detail || requestError.message || 'Connection failed.')
        + (reference ? ` (Reference: ${reference.slice(0, 8)})` : '');
      messageIdRef.current += 1;
      const systemMsg: ChatMessage = {
        id: `message-${messageIdRef.current}`,
        sender: 'system',
        text: errDetail
      };
      setMessages(prev => [...prev, systemMsg]);
    } finally {
      sendingRef.current = false;
      if (mountedRef.current) setSending(false);
    }
  };

  return (
    <div className="flex h-full min-h-0 w-full flex-1 flex-col overflow-hidden bg-white/75 relative">
      {/* Panel Header */}
      <div className="flex min-h-16 flex-wrap items-center justify-between gap-2 px-4 py-3 border-b border-slate-100 bg-slate-50/50 shrink-0">
        <div className="flex items-center gap-3">
          <div className="p-2 bg-brand-blue-light rounded-xl text-brand-blue">
            <MessageSquareCode className="h-5 w-5" />
          </div>
          <div>
            <h3 className="font-display text-sm font-bold text-slate-800">Smart Attendance AI Assistant</h3>
            <span className="text-xs text-slate-400 block mt-0.5">
              Read-only answers from the courses you teach this semester
            </span>
          </div>
        </div>
        
        <div className="flex items-center gap-1.5 px-3 py-1 rounded-full text-[10px] font-bold bg-brand-blue-light text-brand-blue border border-brand-blue/10 font-sans uppercase tracking-wider">
          <Sparkles className="h-3 w-3 text-brand-blue animate-pulse" />
          <span>Backend AI Protected</span>
        </div>
      </div>

      {/* Main Messages View */}
      <div data-chat-body className="relative flex min-h-0 flex-1 flex-col overflow-hidden">
      <div
        ref={messagePaneRef}
        onScroll={handleMessageScroll}
        onWheel={markReaderMoved}
        onTouchMove={markReaderMoved}
        onPointerDown={markReaderMoved}
        aria-busy={historyLoading}
        className="flex-1 overflow-y-auto p-6 bg-slate-50/20"
      >
      <div ref={contentRef} className="space-y-4">
        {historyError && <div role="alert" className="rounded-xl border border-amber-200 bg-amber-50 p-3 text-xs text-amber-800 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-200">
          Saved messages could not be loaded; your history has not been deleted.
          <button className="ml-2 underline font-semibold" onClick={() => { setHistoryError(false); setHistoryLoading(true); setHistoryAttempt(attempt => attempt + 1); }}>Retry history</button>
        </div>}
        {loadingOlder && !historyLoading && (
          <p role="status" className="py-1 text-center text-[10px] font-semibold text-slate-400">Loading older messages…</p>
        )}
        {messages.map((msg) => {
          if (msg.id === 'welcome' && greeting === 'typing') return null;
          const isSystem = msg.sender === 'system';
          const presentation = isSystem && !msg.table ? parseAssistantPresentation(msg.text) : null;
          const wide = presentation || msg.table;
          return (
            <div
              key={msg.id}
              className={`flex gap-3 max-w-[85%] ${wide ? 'w-full max-w-2xl' : ''} ${isSystem ? 'mr-auto text-left' : 'ml-auto flex-row-reverse text-right'}`}
            >
              {/* Profile Orb */}
              <div className={`h-8 w-8 rounded-full shrink-0 flex items-center justify-center border font-sans font-bold text-[10px] ${
                isSystem
                  ? 'bg-brand-blue-light border-brand-blue/10 text-brand-blue'
                  : 'bg-slate-100 border-slate-200 text-slate-500'
              }`}>
                {isSystem ? 'AI' : <AccountAvatar userId={user?.user_id} size={32} className="rounded-full" label="Your profile photo" fallback="ME" />}
              </div>

              {/* Chat Bubble */}
              <div className={`space-y-1.5 ${wide ? 'min-w-0 flex-1' : ''}`}>
                {isSystem && !!msg.steps?.length && <div className="pt-1"><ThinkingTrace steps={msg.steps} seconds={msg.seconds} /></div>}
                <div className={`p-4 text-xs leading-relaxed border shadow-sm ${wide ? 'w-full' : ''} ${
                  isSystem
                    ? 'bg-white border-slate-100 text-slate-700 font-sans rounded-2xl rounded-tl-none'
                    : 'bg-brand-blue border-transparent text-white text-left font-sans rounded-2xl rounded-tr-none shadow-brand-blue/10'
                }`}>
                  {msg.id === 'welcome' && greeting === 'writing'
                    ? <GreetingText text={msg.text} onDone={finishGreeting} />
                    : <AssistantMessageContent text={msg.text} presentation={presentation} table={msg.table} scope={msg.scope} />}
                </div>
              </div>
            </div>
          );
        })}
        {greeting === 'typing' && !historyLoading && <TypingIndicator />}
        {sending && (
          <div className="flex items-start gap-3 mr-auto text-left max-w-[80%]">
            <div className="h-8 w-8 rounded-full shrink-0 flex items-center justify-center border border-brand-blue/10 bg-brand-blue-light text-brand-blue font-sans font-bold text-[10px] shadow-sm">
              AI
            </div>
            <div className="min-w-0 pt-1"><ThinkingTrace active steps={liveSteps} /></div>
          </div>
        )}
      </div>
      </div>
      {/* Initial restore of a saved chat: only a centred loader over a soft breathing glow, clipped inside the chat. */}
      <AnimatePresence>
        {historyLoading && (
          <motion.div key="restore" initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }} transition={{ duration: 0.25 }}
            data-chat-restore
            className="absolute inset-0 z-10 grid place-items-center overflow-hidden bg-white/90 dark:bg-slate-900/90">
            <span aria-hidden="true" className="chat-restore-glow pointer-events-none absolute h-44 w-44 rounded-full bg-brand-blue/30 blur-3xl" />
            <div className="relative flex flex-col items-center gap-3 text-brand-blue">
              <InfinityLoop className="h-12 w-12 text-brand-blue" />
              <p className="text-xs font-semibold text-slate-600 dark:text-slate-300">Loading...</p>
            </div>
          </motion.div>
        )}
      </AnimatePresence>
      </div>

      {/* Chat Form */}
      <div className="p-4 border-t border-slate-100 bg-slate-50/50 shrink-0 space-y-3">
        {/* Quick prompts tags */}
        <p className="text-[10px] text-slate-400">{quickPrompts.length ? 'Suggested next questions · Based on your last question and its results'
          : starters.length ? 'Ways to start · Or ask in your own words below'
          : 'No follow-up suggestions for this answer. Ask your own question below.'}</p>
        {chips.length > 0 && <div aria-label="Suggested questions" className="flex gap-2 overflow-x-auto pb-1 text-[10px] no-scrollbar">
          {chips.map((p, idx) => (
            <button
              key={idx}
              disabled={sending || historyLoading || historyError}
              onClick={() => handleSend(p)}
              className="py-1.5 px-3 bg-white hover:bg-slate-50 border border-slate-200 text-slate-500 hover:text-brand-blue rounded-full font-sans text-[10px] font-semibold tracking-wide cursor-pointer transition-all shrink-0 disabled:opacity-50 shadow-sm"
            >
              {p}
            </button>
          ))}
        </div>}

        {/* Input area */}
        <form
          onSubmit={(e) => {
            e.preventDefault();
            handleSend(input);
          }}
          className="relative bg-white rounded-xl border border-slate-200 focus-within:border-brand-blue focus-within:ring-2 focus-within:ring-brand-blue/10 transition-all flex items-center p-1.5 shadow-sm"
        >
          <TextInput showCounter={false}
            type="text"
            required
            value={input}
            maxLength={2000}
            disabled={sending || historyLoading || historyError}
            onChange={(e) => setInput(e.target.value)}
            placeholder="Query database... (e.g. show me Lee's active sessions)"
            className="flex-grow bg-transparent text-xs text-slate-700 pl-3.5 pr-12 py-3 focus:outline-none placeholder:text-slate-400 font-sans"
          />
          <div className="absolute right-2 flex items-center gap-1">
            <button
              type="submit"
              aria-label="Send message"
              disabled={sending || historyLoading || historyError || !input.trim()}
              className="p-2.5 bg-brand-blue hover:bg-brand-blue-hover text-white rounded-lg transition-all cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed flex items-center justify-center shrink-0 shadow-md shadow-brand-blue/10"
            >
              <Send className="h-3.5 w-3.5" />
            </button>
          </div>
        </form>
      </div>
    </div>
  );
};

export const Chatbot: React.FC = () => {
  const { user } = useAuth();
  return <ChatWorkspace key={user?.user_id} renderThread={(tab, active, update) =>
    <ChatThread tab={tab} active={active} update={update} />} />;
};


