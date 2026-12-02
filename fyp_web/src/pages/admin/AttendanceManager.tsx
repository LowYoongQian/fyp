import { FloatingPanel } from '../../components/FloatingPanel';
import { TextInput } from '../../components/LimitedTextField';
import React, { useState, useEffect, useMemo, useRef } from 'react';
import { createPortal } from 'react-dom';
import { apiService } from '../../services/api';
import { useNotificationTarget } from '../../context/NotificationTargetContext';
import { revealNotificationTarget } from '../../utils/notificationTarget';
import { attendanceDateTime, attendanceSource } from '../../utils/attendanceTime';
import type { AdminSession, AdminAttendanceRecord, TimetableFilter } from '../../services/api';
import { swalSuccess, swalError } from '../../utils/swal';
import {
  UserCheck,
  Search,
  X,
  Wifi,
  User,
  CalendarDays,
  Info,
  Loader2,
  CheckCircle,
  XCircle,
  Clock,
  BookOpen,
  Filter,
  RefreshCw,
  ChevronDown,
  Check,
  Eye
} from 'lucide-react';
import { LoadingRegion, ShimmerTableSkeleton, ShimmerTimetablePicker } from '../../components/Shimmer';
import { InfinityLoop } from '../../components/loading-ui/infinity';
import { ProgrammeCoursePicker } from '../../components/ProgrammeCoursePicker';
import { cancelled, useProgrammeCourse } from '../../hooks/useProgrammeCourse';
import type { Loaded } from '../../hooks/useProgrammeCourse';
import { SubmissionDateTimePicker } from '../../components/SubmissionDateTimePicker';
import { auditRangeParams, type AuditRange } from '../../utils/auditRange';
import { getMalaysiaDate } from '../../utils/campusCalendar';
import { localMinute } from '../../utils/submissionTime';

const NO_RANGE: AuditRange = { from: '', until: '' };
// The class's own role uses the timetable's word (Lecture); the staff member's roles use the assignment words (Lecturer).
const ROLE_NAME: Record<string, string> = { Lecture: 'Lecturer' };

/** Every teaching role the staff member holds in this course; this class's own role, when known, is first and highlighted. */
const RoleChips: React.FC<{ session: AdminSession }> = ({ session }) => {
  const own = session.lecturer_role ? ROLE_NAME[session.lecturer_role] || session.lecturer_role : null;
  const held = session.lecturer_roles || [];
  const roles = own ? [own, ...held.filter(role => role !== own)] : held;
  if (!roles.length) return <span className="text-slate-400" title="No teaching role on record">—</span>;
  return (
    <div className="flex min-w-[8.5rem] max-w-[11rem] flex-wrap gap-1">
      {roles.map(role => (
        <span key={role} title={role === own ? 'Role in this class' : 'Also teaches this course as'}
          className={`inline-flex h-6 items-center rounded-full border px-2 text-[10px] font-bold ${role === own ? 'border-blue-200 bg-blue-50 text-brand-blue' : 'border-slate-200 bg-slate-50 text-slate-600'}`}>
          {role}
        </span>
      ))}
    </div>
  );
};

const groupName = (group: string) => group.startsWith('G') ? `Group ${group.slice(1)}` : group === 'All' ? 'Whole course' : group;
const shortTime = (value?: string | null) => attendanceDateTime(value).replace(/:\d\d (?=[ap]m)/i, ' ');
/** "20 Nov 2026, 04:00 pm – 06:00 pm" (the end's date only when it is another day). */
const classTime = (session: AdminSession) => {
  const start = shortTime(session.scheduled_start || session.opened_at), end = shortTime(session.scheduled_end);
  const [startDay, startAt] = start.split(', '), [endDay, endAt] = end.split(', ');
  if (!startAt) return 'Time not set';
  return endAt ? `${startDay}, ${startAt} – ${endDay === startDay ? endAt : end}` : start;
};

/** The class date over its start–end time. */
const ClassTimeCell: React.FC<{ session: AdminSession }> = ({ session }) => {
  const text = classTime(session), cut = text.indexOf(', ');
  if (cut < 0) return <span className="text-slate-400">{text}</span>;
  return <><span className="block whitespace-nowrap font-semibold text-slate-700">{text.slice(0, cut)}</span><span className="block whitespace-nowrap text-[11px] text-slate-500">{text.slice(cut + 2)}</span></>;
};

/** When the class was really opened and closed: the time alone on the class's own day, otherwise the date too. */
const OpenedClosedCell: React.FC<{ session: AdminSession }> = ({ session }) => {
  const day = shortTime(session.scheduled_start || session.opened_at).split(', ')[0];
  const stamp = (value?: string | null) => { const text = shortTime(value), [date, time] = text.split(', '); return time && date === day ? time : text; };
  return <>
    <span className="block text-[11px]"><span className="text-slate-400">Opened at </span><span className="font-semibold text-slate-700">{stamp(session.opened_at)}</span></span>
    <span className="mt-0.5 block text-[11px]"><span className="text-slate-400">Closed at </span>{session.is_open
      ? <span className="inline-flex items-center gap-1 font-semibold text-brand-blue"><Clock className="h-3 w-3 shrink-0 motion-safe:animate-spin" />In progress</span>
      : <span className="font-semibold text-slate-700">{stamp(session.closed_at)}</span>}</span>
  </>;
};

/** A Malaysia-time instant as the date over the time, so the column never wraps mid-date. */
const WhenCell: React.FC<{ value?: string | null }> = ({ value }) => {
  const text = attendanceDateTime(value);
  const [day, time] = text.split(', ');
  if (!time) return <span className="text-slate-400">{text}</span>;
  return <><span className="block whitespace-nowrap font-semibold text-slate-700">{day}</span><span className="block whitespace-nowrap text-[11px] text-slate-400">{time}</span></>;
};

interface FilterOption {
  value: string;
  label: string;
  description?: string;
}

const FilterDropdown: React.FC<{
  value: string;
  options: FilterOption[];
  onChange: (value: string) => void;
  icon: React.ElementType;
}> = ({ value, options, onChange, icon: Icon }) => {
  const [open, setOpen] = useState(false);
  const dropdownRef = useRef<HTMLDivElement>(null);
  const selected = options.find(option => option.value === value) || options[0];

  useEffect(() => {
    const close = (event: MouseEvent) => {
      if (!dropdownRef.current?.contains(event.target as Node)) setOpen(false);
    };
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false);
    };
    document.addEventListener('mousedown', close);
    document.addEventListener('keydown', closeOnEscape);
    return () => {
      document.removeEventListener('mousedown', close);
      document.removeEventListener('keydown', closeOnEscape);
    };
  }, []);

  return (
    <div ref={dropdownRef} className={`relative ${open ? 'z-40' : ''}`}>
      <button
        type="button"
        aria-haspopup="listbox"
        aria-expanded={open}
        onClick={() => setOpen(current => !current)}
        className={`flex h-10 w-full items-center gap-2 rounded-xl border bg-white px-3 text-left text-xs font-semibold shadow-xs transition-all dark:bg-slate-900 ${open ? 'border-brand-blue ring-2 ring-brand-blue/10 dark:border-blue-500' : 'border-slate-200 hover:border-slate-300 dark:border-slate-700 dark:hover:border-slate-600'}`}
      >
        <Icon className="h-4 w-4 shrink-0 text-slate-400 dark:text-slate-500" />
        <span className="min-w-0 flex-1 truncate text-slate-700 dark:text-slate-200">{selected?.label}</span>
        <ChevronDown className={`h-4 w-4 shrink-0 text-slate-400 transition-transform duration-200 ${open ? 'rotate-180 text-brand-blue dark:text-blue-400' : ''}`} />
      </button>

      {open && (
        <FloatingPanel role="listbox" className="absolute left-0 right-0 top-full mt-1.5 max-h-64 overflow-y-auto rounded-xl border border-slate-200 bg-white p-1.5 shadow-xl animate-in fade-in zoom-in-95 duration-150 dark:border-slate-700 dark:bg-slate-900 custom-scrollbar">
          {options.map(option => {
            const isSelected = option.value === value;
            return (
              <button
                key={option.value}
                type="button"
                role="option"
                aria-selected={isSelected}
                onClick={() => {
                  onChange(option.value);
                  setOpen(false);
                }}
                className={`flex w-full items-center gap-2 rounded-lg px-3 py-2.5 text-left transition-colors ${isSelected ? 'bg-blue-50 text-brand-blue dark:bg-blue-500/10 dark:text-blue-400' : 'text-slate-700 hover:bg-slate-50 dark:text-slate-300 dark:hover:bg-slate-800'}`}
              >
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-xs font-bold">{option.label}</span>
                  {option.description && <span className="mt-0.5 block truncate text-[10px] font-medium text-slate-400 dark:text-slate-500">{option.description}</span>}
                </span>
                {isSelected && <Check className="h-4 w-4 shrink-0" />}
              </button>
            );
          })}
        </FloatingPanel>
      )}
    </div>
  );
};

export const AttendanceManager: React.FC = () => {
  // The chosen programme and course come first; no class is requested or shown until both are chosen.
  const [programme, setProgramme] = useState('');
  const [course, setCourse] = useState('');
  const [result, setResult] = useState<Loaded<AdminSession>>({ key: '', status: 'loading', items: [] });
  const [sessionsTry, setSessionsTry] = useState(0);

  // QOL Search & Filter States
  const [searchQuery, setSearchQuery] = useState('');
  const [statusFilter, setStatusFilter] = useState<'all' | 'active' | 'closed'>('all');
  const [selectedGroup, setSelectedGroup] = useState<string>('all');
  const [selectedStaff, setSelectedStaff] = useState<string>('all');
  const [range, setRange] = useState<AuditRange>(NO_RANGE);
  const [isFilterDrawerOpen, setIsFilterDrawerOpen] = useState(false);
  const malaysiaNow = localMinute(getMalaysiaDate());

  // Table Pagination States
  const [page, setPage] = useState<number>(1);
  const limit = 10; // Items per page
  const [pageChanging, setPageChanging] = useState(false);

  // Selected session for attendance details modal
  const [selectedSession, setSelectedSession] = useState<AdminSession | null>(null);
  const [attendanceList, setAttendanceList] = useState<AdminAttendanceRecord[]>([]);
  const [modalLoading, setModalLoading] = useState(false);
  const [modalError, setModalError] = useState<string | null>(null);
  const [studentSearchQuery, setStudentSearchQuery] = useState('');
  const [modalStatusFilter, setModalStatusFilter] = useState<'all' | 'present' | 'absent' | 'leave' | 'unmarked'>('all');
  const [submittingStudentId, setSubmittingStudentId] = useState<number | string | null>(null);
  const attendanceDialogRef = useRef<HTMLDivElement>(null);
  const modalRequest = useRef<AbortController | null>(null);

  // Changing the programme or course clears the old results and every choice made inside them, so nothing stale can act on another course.
  const choose = (nextProgramme: string, nextCourse: string) => {
    modalRequest.current?.abort();
    setProgramme(nextProgramme); setCourse(nextCourse);
    setSearchQuery(''); setStatusFilter('all'); setSelectedGroup('all'); setSelectedStaff('all'); setRange(NO_RANGE); setPage(1);
    setSelectedSession(null); setAttendanceList([]); setModalError(null);
  };
  const scope = useProgrammeCourse(programme, course, choose);
  const { programmes, chosen } = scope;
  const key = chosen ? `${programme}|${course}` : '';
  const filter: TimetableFilter = { programmeId: programme, courseId: course };

  useEffect(() => {
    if (!key) return;
    const controller = new AbortController();
    apiService.adminGetSessions({ programmeId: programme, courseId: course }, controller.signal)
      .then(items => { if (!controller.signal.aborted) setResult({ key, status: 'ready', items }); })
      .catch(error => { if (!cancelled(error) && !controller.signal.aborted) setResult({ key, status: 'failed', items: [] }); });
    return () => controller.abort();
    // One load per chosen course (and per Refresh); older requests are cancelled so a slow answer never replaces the current course.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, sessionsTry]);
  const current = result.key === key ? result : { key, status: 'loading' as const, items: [] as AdminSession[] };
  const sessions = current.items;
  const loading = !!key && current.status === 'loading';
  const error = current.status === 'failed' ? 'Could not load classes. Please try again.' : null;
  const refresh = () => { setResult({ key: '', status: 'loading', items: [] }); setSessionsTry(count => count + 1); };

  // Notification target: the server says which programme and course the class belongs to, that choice is restored, and the class is found in
  // that course's own list (nothing else is loaded or highlighted).
  const { pending, resolve } = useNotificationTarget('admin_attendance');
  const [focusSession, setFocusSession] = useState<{ id: string; nonce: number } | null>(null);
  const [wanted, setWanted] = useState<{ id: string; nonce: number } | null>(null);
  useEffect(() => {
    if (!pending || pending.target.kind !== 'class') return;
    const { classId } = pending.target, { nonce } = pending;
    const controller = new AbortController();
    apiService.adminGetSessionScope(classId, controller.signal).then(info => {
      if (controller.signal.aborted) return;
      choose(info.programme_id, info.course_id);
      setWanted({ id: classId, nonce });
    }).catch(error => {
      if (controller.signal.aborted) return;
      resolve?.(nonce, (error as { response?: { status?: number } })?.response?.status === 404 ? 'missing' : 'error');
    });
    return () => controller.abort();
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pending?.nonce]);
  useEffect(() => {
    if (!wanted || !key || current.status === 'loading') return;
    const index = current.status === 'ready' ? sessions.findIndex(item => String(item.id) === wanted.id) : -1;
    setWanted(null);
    if (index < 0) return resolve?.(wanted.nonce, current.status === 'failed' ? 'error' : 'missing');
    setPage(Math.floor(index / limit) + 1);
    setFocusSession(wanted);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [wanted, key, current.status]);

  // The class group and staff filters narrow the chosen course's own list.
  const uniqueGroups = useMemo(() => {
    const set = new Set<string>();
    sessions.forEach(s => {
      if (s.class_group) set.add(s.class_group);
    });
    return Array.from(set).sort();
  }, [sessions]);

  const uniqueStaff = useMemo(() => {
    const set = new Set<string>();
    sessions.forEach(s => {
      if (s.lecturer_name) set.add(s.lecturer_name);
    });
    return Array.from(set).sort();
  }, [sessions]);

  const groupFilterOptions = useMemo<FilterOption[]>(() => [
    { value: 'all', label: `All Groups (${uniqueGroups.length})`, description: 'Show every class group' },
    ...uniqueGroups.map(group => ({ value: group, label: group.startsWith('G') ? `Group ${group.replace('G', '')}` : group })),
  ], [uniqueGroups]);

  const staffFilterOptions = useMemo<FilterOption[]>(() => [
    { value: 'all', label: `All Staff (${uniqueStaff.length})`, description: 'Show every lecturer' },
    ...uniqueStaff.map(staff => ({ value: staff, label: staff })),
  ], [uniqueStaff]);

  // Class start in Malaysia time: From includes its minute, Until includes the whole of its minute (the audit log's rule).
  const bounds = useMemo(() => {
    const params = auditRangeParams(range);
    return { from: params.created_from ? Date.parse(params.created_from) : -Infinity, to: params.created_to ? Date.parse(params.created_to) : Infinity };
  }, [range]);

  // Combined QOL Filtered Sessions
  const filteredSessions = useMemo(() => {
    return sessions.filter(s => {
      if (range.from || range.until) {
        const at = Date.parse(s.scheduled_start || s.opened_at || '');
        if (!(at >= bounds.from && at < bounds.to)) return false;
      }
      // 1. Status Filter
      if (statusFilter === 'active' && !s.is_open && s.status !== 'Active') return false;
      if (statusFilter === 'closed' && (s.is_open || s.status === 'Active')) return false;

      // 3. Class Group Filter
      if (selectedGroup !== 'all' && s.class_group !== selectedGroup) return false;

      // 4. Staff Filter
      if (selectedStaff !== 'all' && s.lecturer_name !== selectedStaff) return false;

      // 5. Text Search (Course code, name, staff, group)
      if (searchQuery.trim().length > 0) {
        const q = searchQuery.toLowerCase().trim();
        const matchCourseCode = s.course_code.toLowerCase().includes(q);
        const matchCourseName = s.course_name.toLowerCase().includes(q);
        const matchLecturer = s.lecturer_name.toLowerCase().includes(q);
        const matchGroup = s.class_group.toLowerCase().includes(q);
        const matchRole = [s.lecturer_role || '', ...(s.lecturer_roles || [])].some(role => role.toLowerCase().includes(q));

        if (!matchCourseCode && !matchCourseName && !matchLecturer && !matchGroup && !matchRole) {
          return false;
        }
      }

      return true;
    });
  }, [sessions, statusFilter, selectedGroup, selectedStaff, searchQuery, range, bounds]);

  // Table Pagination Computations
  const totalCount = filteredSessions.length;
  const totalPages = Math.max(1, Math.ceil(totalCount / limit));
  const startIndex = (page - 1) * limit;
  const endIndex = Math.min(page * limit, totalCount);

  const paginatedSessions = useMemo(() => {
    return filteredSessions.slice(startIndex, endIndex);
  }, [filteredSessions, startIndex, endIndex]);

  useEffect(() => {
    if (!focusSession) return;
    const row = document.querySelector<HTMLElement>(`[data-session-id="${focusSession.id}"]`);
    if (!row) return;
    revealNotificationTarget(row);
    resolve?.(focusSession.nonce, 'opened');
    setFocusSession(null);
  }, [focusSession, paginatedSessions, resolve]);

  const handlePageChange = (newPage: number) => {
    if (newPage === page || newPage < 1 || newPage > totalPages) return;
    setPageChanging(true);
    setPage(newPage);
    setTimeout(() => {
      setPageChanging(false);
    }, 300);
  };

  const resetFilters = () => {
    setSearchQuery('');
    setStatusFilter('all');
    setSelectedGroup('all');
    setSelectedStaff('all');
    setRange(NO_RANGE);
    setPage(1);
  };

  const isFilterActive = searchQuery !== '' || statusFilter !== 'all' || selectedGroup !== 'all' || selectedStaff !== 'all' || !!range.from || !!range.until;
  const drawerFilterActive = selectedGroup !== 'all' || selectedStaff !== 'all';

  // Session Attendance Modal Logic
  const openAttendanceModal = async (session: AdminSession) => {
    setSelectedSession(session);
    setAttendanceList([]);
    setModalError(null);
    setModalLoading(true);
    setStudentSearchQuery('');
    setModalStatusFilter('all');
    modalRequest.current?.abort();
    const controller = new AbortController();
    modalRequest.current = controller;
    try {
      const data = await apiService.adminGetSessionAttendance(session.id, filter, controller.signal);
      if (!controller.signal.aborted) setAttendanceList(data.attendance_list || []);
    } catch (err: unknown) {
      if (controller.signal.aborted) return;
      setModalError('Could not load this class. Please try again.');
      console.error(err);
    } finally {
      if (!controller.signal.aborted) setModalLoading(false);
    }
  };

  const closeAttendanceModal = () => {
    setSelectedSession(null);
    setAttendanceList([]);
    setModalError(null);
  };

  useEffect(() => {
    if (!selectedSession) return;

    const dialog = attendanceDialogRef.current;
    const previouslyFocused = document.activeElement as HTMLElement | null;
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';

    const focusableSelector = [
      'button:not([disabled])',
      'input:not([disabled])',
      'select:not([disabled])',
      'textarea:not([disabled])',
      '[href]',
      '[tabindex]:not([tabindex="-1"])',
    ].join(',');

    const focusDialog = window.requestAnimationFrame(() => {
      const firstFocusable = dialog?.querySelector<HTMLElement>(focusableSelector);
      (firstFocusable || dialog)?.focus();
    });

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        closeAttendanceModal();
        return;
      }

      if (event.key !== 'Tab' || !dialog) return;
      const focusable = Array.from(dialog.querySelectorAll<HTMLElement>(focusableSelector));
      if (focusable.length === 0) {
        event.preventDefault();
        dialog.focus();
        return;
      }

      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };

    document.addEventListener('keydown', handleKeyDown);
    return () => {
      window.cancelAnimationFrame(focusDialog);
      document.removeEventListener('keydown', handleKeyDown);
      document.body.style.overflow = previousOverflow;
      previouslyFocused?.focus();
    };
  }, [selectedSession]);

  const handleToggleStatus = async (record: AdminAttendanceRecord) => {
    if (!selectedSession) return;
    setSubmittingStudentId(record.student_id);
    const newStatus = record.status === 'present' ? 'absent' : 'present';
    
    try {
      const saved = await apiService.adminUpdateAttendance(selectedSession.id, record.student_id, {
        status: newStatus,
        wifi_verified: record.wifi_verified,
        liveness_passed: record.liveness_passed
      }, filter);
      
      setAttendanceList(prev => prev.map(item => item.student_id === record.student_id
        ? { ...item, status: newStatus, marked_at: saved.marked_at, method: saved.method } : item));
      await swalSuccess(
        'Attendance Updated',
        `${record.student_name} marked as ${newStatus}.`
      );
    } catch (err: any) {
      await swalError('Update Failed', err.response?.data?.detail || 'Failed to update attendance status.');
    } finally {
      setSubmittingStudentId(null);
    }
  };

  const handleToggleOverride = async (record: AdminAttendanceRecord, type: 'wifi' | 'liveness') => {
    if (!selectedSession || record.status !== 'present') return;
    setSubmittingStudentId(record.student_id);
    const updatedWifi = type === 'wifi' ? !record.wifi_verified : record.wifi_verified;
    const updatedLiveness = type === 'liveness' ? !record.liveness_passed : record.liveness_passed;

    try {
      const saved = await apiService.adminUpdateAttendance(selectedSession.id, record.student_id, {
        status: 'present',
        wifi_verified: updatedWifi,
        liveness_passed: updatedLiveness
      }, filter);

      setAttendanceList(prev => prev.map(item => item.student_id === record.student_id
        ? { ...item, wifi_verified: updatedWifi, liveness_passed: updatedLiveness, marked_at: saved.marked_at, method: saved.method } : item));
      await swalSuccess(
        'Override Applied',
        `${type === 'wifi' ? 'WiFi' : 'Liveness'} flag updated for ${record.student_name}.`
      );
    } catch (err: any) {
      await swalError('Update Failed', err.response?.data?.detail || 'Failed to update verification override.');
    } finally {
      setSubmittingStudentId(null);
    }
  };

  // Filter students inside modal
  const filteredAttendance = useMemo(() => {
    return attendanceList.filter(r => {
      if (modalStatusFilter === 'present' && r.status !== 'present') return false;
      if (modalStatusFilter === 'absent' && r.status !== 'absent') return false;
      if (modalStatusFilter === 'unmarked' && r.status !== 'unmarked') return false;
      if (modalStatusFilter === 'leave' && r.status !== 'leave' && !r.status.startsWith('mc_')) return false;
      if (studentSearchQuery.trim()) {
        const q = studentSearchQuery.toLowerCase().trim();
        return r.student_name.toLowerCase().includes(q) || r.student_code.toLowerCase().includes(q);
      }
      return true;
    });
  }, [attendanceList, modalStatusFilter, studentSearchQuery]);


  const activeSessionCount = sessions.filter(s => s.is_open || s.status === 'Active').length;
  const closedSessionCount = sessions.length - activeSessionCount;

  return (
    <div className="space-y-6">
      {/* Top Header Card */}
      <div className="uipro-card bg-white/75 backdrop-blur-md relative overflow-hidden">
        <div className="flex flex-col md:flex-row md:items-center justify-between gap-4 relative z-10">
          <div className="space-y-1">
            <h2 className="text-xl font-display font-bold text-slate-900 flex items-center gap-2.5">
              <UserCheck className="h-5.5 w-5.5 text-brand-blue" />
              Attendance
            </h2>
            <p className="text-xs text-slate-500 font-sans">
              View class sessions and student attendance records.
            </p>
          </div>
          <div className="flex items-center gap-2 self-start md:self-auto">
            <button
              onClick={refresh}
              disabled={!key || loading}
              className="uipro-button uipro-button-secondary py-2 px-3.5 text-xs flex items-center gap-2 cursor-pointer"
            >
              <RefreshCw className={`h-3.5 w-3.5 text-slate-500 ${loading ? 'animate-spin' : ''}`} />
              Refresh Sessions
            </button>
          </div>
        </div>
      </div>

      {programmes.status === 'loading' ? <LoadingRegion label="Loading programmes…" className="space-y-5"><ShimmerTimetablePicker /></LoadingRegion>
        : <ProgrammeCoursePicker scope={scope} title="Course" />}

      {/* Controls & Table Container: only once a programme and course are chosen */}
      {chosen && <div className="uipro-card space-y-5">
        {/* QOL Category Filter Tabs */}
        <div className="flex flex-wrap items-center justify-between gap-3 pb-2 border-b border-slate-100">
          <div className="flex items-center gap-1.5 bg-slate-100/80 p-1 rounded-xl">
            <button
              type="button"
              onClick={() => { setStatusFilter('all'); setPage(1); }}
              className={`px-3.5 py-1.5 rounded-lg text-xs font-semibold transition-all cursor-pointer ${
                statusFilter === 'all'
                  ? 'bg-white text-slate-800 shadow-sm border border-slate-200/60'
                  : 'text-slate-500 hover:text-slate-800'
              }`}
            >
              All Sessions ({sessions.length})
            </button>
            <button
              type="button"
              onClick={() => { setStatusFilter('active'); setPage(1); }}
              className={`px-3.5 py-1.5 rounded-lg text-xs font-semibold transition-all cursor-pointer flex items-center gap-1.5 ${
                statusFilter === 'active'
                  ? 'bg-white text-emerald-700 shadow-sm border border-emerald-200'
                  : 'text-slate-500 hover:text-emerald-600'
              }`}
            >
              <span className="w-2 h-2 rounded-full bg-emerald-500 animate-pulse" />
              Active ({activeSessionCount})
            </button>
            <button
              type="button"
              onClick={() => { setStatusFilter('closed'); setPage(1); }}
              className={`px-3.5 py-1.5 rounded-lg text-xs font-semibold transition-all cursor-pointer ${
                statusFilter === 'closed'
                  ? 'bg-white text-slate-800 shadow-sm border border-slate-200/60'
                  : 'text-slate-500 hover:text-slate-800'
              }`}
            >
              Not Open ({closedSessionCount})
            </button>
          </div>

          {/* Group and staff filters stay one click away; search and dates are always shown. */}
          <button
            type="button"
            aria-expanded={isFilterDrawerOpen || drawerFilterActive}
            onClick={() => setIsFilterDrawerOpen(!isFilterDrawerOpen)}
            className={`px-3 py-1.5 rounded-xl border text-xs font-semibold flex items-center gap-2 transition-all cursor-pointer ${
              drawerFilterActive
                ? 'bg-brand-blue-light text-brand-blue border-brand-blue/20'
                : 'bg-slate-50 border-slate-200 text-slate-600 hover:bg-slate-100'
            }`}
          >
            <Filter className="h-3.5 w-3.5" />
            <span>Filter Criteria</span>
            {drawerFilterActive && (
              <span className="w-2 h-2 rounded-full bg-brand-blue" />
            )}
            <ChevronDown className={`h-3.5 w-3.5 transition-transform ${isFilterDrawerOpen ? 'rotate-180' : ''}`} />
          </button>
        </div>

        {/* Search and class date/time range, always visible */}
        <div className="grid grid-cols-1 items-end gap-3 sm:grid-cols-2 xl:grid-cols-[minmax(0,1.25fr)_minmax(0,1fr)_minmax(0,1fr)_auto]">
          <div className="min-w-0 sm:col-span-2 xl:col-span-1">
            <label htmlFor="attendance-class-search" className="mb-1.5 block text-xs text-slate-500 dark:text-slate-400">Search</label>
            <div className="relative">
              <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-slate-400" />
              <TextInput showCounter={false}
                id="attendance-class-search"
                type="search"
                placeholder="Course, staff, role or group"
                value={searchQuery}
                onChange={(e) => { setSearchQuery(e.target.value); setPage(1); }}
                className="h-11 w-full rounded-xl border border-slate-200 bg-slate-50 pl-9 pr-3 text-xs text-slate-800 placeholder:text-slate-400 focus:border-brand-blue focus:outline-none focus:ring-2 focus:ring-brand-blue/20 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-100"
              />
            </div>
          </div>
          <SubmissionDateTimePicker label="From" value={range.from} now={malaysiaNow} zoneLabel="Malaysia time" max={range.until || undefined}
            onChange={from => { setRange(current => ({ ...current, from })); setPage(1); }} />
          <SubmissionDateTimePicker label="Until" value={range.until} now={malaysiaNow} zoneLabel="Malaysia time" min={range.from || undefined}
            onChange={until => { setRange(current => ({ ...current, until })); setPage(1); }} />
          <button type="button" onClick={() => { setRange(NO_RANGE); setPage(1); }} disabled={!range.from && !range.until}
            className="uipro-button uipro-button-secondary h-11 px-4 text-xs sm:col-span-2 xl:col-span-1">Clear dates</button>
        </div>
        <p className="-mt-2 text-[11px] text-slate-500 dark:text-slate-400">Dates match the class start time, in Malaysia time.</p>

        {(isFilterDrawerOpen || drawerFilterActive) && (
          <div className="p-4 bg-slate-50/80 border border-slate-200/70 rounded-xl space-y-3 animate-in fade-in duration-150">
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              {/* Class Group Filter */}
              <div className="space-y-1">
                <label className="text-[9.5px] font-bold uppercase tracking-wider text-slate-400">Class Group</label>
                <FilterDropdown
                  value={selectedGroup}
                  options={groupFilterOptions}
                  icon={UserCheck}
                  onChange={(next) => { setSelectedGroup(next); setPage(1); }}
                />
              </div>

              {/* 3. Staff / Lecturer Filter */}
              <div className="space-y-1">
                <label className="text-[9.5px] font-bold uppercase tracking-wider text-slate-400">Staff / Lecturer</label>
                <FilterDropdown
                  value={selectedStaff}
                  options={staffFilterOptions}
                  icon={User}
                  onChange={(next) => { setSelectedStaff(next); setPage(1); }}
                />
              </div>
            </div>
          </div>
        )}

        {isFilterActive && (
          <div className="flex items-center justify-between rounded-xl bg-blue-50/60 px-3 py-2 dark:bg-blue-500/10">
            <span className="text-[11px] text-slate-600 font-medium dark:text-slate-300">
              Found <strong className="text-slate-800 dark:text-white">{totalCount}</strong> matching sessions
            </span>
            <button
              type="button"
              onClick={resetFilters}
              className="text-xs font-bold text-danger-red hover:underline flex items-center gap-1 cursor-pointer"
            >
              <X className="h-3.5 w-3.5" /> Clear All Filters
            </button>
          </div>
        )}

        {/* Sessions Table Output */}
        {loading || pageChanging ? (
          <LoadingRegion label="Loading classes…">
            <ShimmerTableSkeleton
              headers={['Course', 'Staff Name', 'Role', 'Group', 'Class time', 'Opened / closed', 'Status', 'Actions']}
              rows={limit}
              showPagination={true}
            />
          </LoadingRegion>
        ) : error ? (
          <div role="alert" className="space-y-3 py-12 text-center text-danger-red font-sans text-xs bg-danger-red-light border border-danger-red/10 rounded-xl">
            <p>{error}</p>
            <button type="button" onClick={refresh} className="uipro-button uipro-button-secondary inline-flex items-center gap-2"><RefreshCw className="h-3.5 w-3.5" />Retry</button>
          </div>
        ) : filteredSessions.length === 0 ? (
          <div className="py-16 text-center text-slate-400 font-sans text-xs border border-dashed border-slate-200 rounded-xl space-y-2">
            <p className="font-semibold text-slate-600">{sessions.length === 0 ? 'No classes yet for this course.' : 'No classes match.'}</p>
            {sessions.length > 0 && <p className="text-[11px] text-slate-400">Clear the filters to see them all.</p>}
            {isFilterActive && (
              <button
                type="button"
                onClick={resetFilters}
                className="mt-2 py-1.5 px-4 bg-slate-100 hover:bg-slate-200/80 rounded-xl text-xs font-bold text-slate-700 transition-all cursor-pointer inline-flex items-center gap-1.5"
              >
                <X className="h-3.5 w-3.5" /> Clear Filters
              </button>
            )}
          </div>
        ) : (
          <div className="space-y-4">
            <div className="overflow-x-auto">
              <table className="w-full text-left border-collapse font-sans text-xs">
                <thead>
                  <tr className="border-b border-slate-100 text-slate-400 font-bold uppercase tracking-wider">
                    <th className="py-3 px-4">Course</th>
                    <th className="py-3 px-4">Staff Name</th>
                    <th className="py-3 px-4">Role</th>
                    <th className="py-3 px-4">Group</th>
                    <th className="py-3 px-4">Class time (MYT)</th>
                    <th className="py-3 px-4">Opened / closed</th>
                    <th className="py-3 px-4">Status</th>
                    <th className="py-3 px-4 text-right">Actions</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100/50">
                  {paginatedSessions.map((session) => (
                    <tr key={session.id} data-session-id={String(session.id)} className="hover:bg-slate-50/50 transition-colors group">
                      <td className="py-3.5 px-4 font-semibold text-slate-800">
                        <div className="flex items-center gap-2">
                          <BookOpen className="h-3.5 w-3.5 text-slate-400 shrink-0" />
                          <div>
                            <p className="font-bold text-slate-800">{session.course_code}</p>
                            <p className="text-[10px] text-slate-400 font-medium truncate max-w-[200px]">{session.course_name}</p>
                          </div>
                        </div>
                      </td>
                      <td className="py-3.5 px-4 text-slate-600 font-medium">
                        <div className="flex items-center gap-1.5">
                          <User className="h-3 w-3 text-slate-400 shrink-0" />
                          <span>{session.lecturer_name}</span>
                        </div>
                      </td>
                      <td className="py-3.5 px-4">
                        <RoleChips session={session} />
                      </td>
                      <td className="py-3.5 px-4 whitespace-nowrap text-slate-700 font-semibold">
                        {groupName(session.class_group)}
                      </td>
                      <td className="py-3.5 px-4"><ClassTimeCell session={session} /></td>
                      <td className="py-3.5 px-4 whitespace-nowrap">
                        <OpenedClosedCell session={session} />
                      </td>
                      <td className="py-3.5 px-4">
                        {session.status === 'Active' || session.is_open ? (
                          <span className="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-[10px] font-bold bg-success-green-light text-success-green border border-success-green/10">
                            <span className="w-1.5 h-1.5 rounded-full bg-success-green animate-ping shrink-0" />
                            <span>Active</span>
                          </span>
                        ) : session.status === 'On Going' ? (
                          <span className="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-[10px] font-bold bg-blue-50 text-blue-600 border border-blue-100">
                            <span className="w-1.5 h-1.5 rounded-full bg-blue-500 animate-pulse shrink-0" />
                            <span>On Going</span>
                          </span>
                        ) : (
                          <span className="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-[10px] font-bold bg-slate-100 text-slate-500 border border-slate-200">
                            <span>{session.status || 'Closed'}</span>
                          </span>
                        )}
                      </td>
                      <td className="py-3.5 px-4 text-right">
                        <button
                          onClick={() => openAttendanceModal(session)}
                          className="inline-flex h-8 items-center justify-center gap-1.5 rounded-lg border border-blue-200 bg-blue-50 px-3 text-[10px] font-bold text-brand-blue transition-colors hover:border-blue-300 hover:bg-blue-100 cursor-pointer"
                        >
                          <Eye className="h-3.5 w-3.5" />
                          View
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            {/* Standard Table Pagination Footer (Matches Staff/Students format) */}
            <div className="flex flex-col sm:flex-row items-center justify-between gap-4 pt-4 border-t border-slate-100 text-xs font-semibold text-slate-500 mt-4">
              <div>
                Showing <span className="font-bold text-slate-700">{totalCount > 0 ? startIndex + 1 : 0}</span> to{' '}
                <span className="font-bold text-slate-700">{endIndex}</span> of{' '}
                <span className="font-bold text-slate-700">{totalCount}</span> class sessions
              </div>

              <div className="flex items-center gap-3">
                <button
                  type="button"
                  disabled={page === 1 || pageChanging}
                  onClick={() => handlePageChange(1)}
                  className="py-1.5 px-3 bg-slate-50 hover:bg-slate-100/80 border border-slate-200 rounded-lg text-xs font-semibold text-slate-700 transition-all disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
                >
                  First
                </button>
                <button
                  type="button"
                  disabled={page === 1 || pageChanging}
                  onClick={() => handlePageChange(page - 1)}
                  className="py-1.5 px-3 bg-slate-50 hover:bg-slate-100/80 border border-slate-200 rounded-lg text-xs font-semibold text-slate-700 transition-all disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
                >
                  Previous
                </button>
                <span className="text-slate-650">
                  Page <span className="font-bold text-slate-800">{page}</span> of <span className="font-bold text-slate-800">{totalPages}</span>
                </span>
                <button
                  type="button"
                  disabled={page >= totalPages || pageChanging}
                  onClick={() => handlePageChange(page + 1)}
                  className="py-1.5 px-3 bg-slate-50 hover:bg-slate-100/80 border border-slate-200 rounded-lg text-xs font-semibold text-slate-700 transition-all disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
                >
                  Next
                </button>
                <button
                  type="button"
                  disabled={page >= totalPages || pageChanging}
                  onClick={() => handlePageChange(totalPages)}
                  className="py-1.5 px-3 bg-slate-50 hover:bg-slate-100/80 border border-slate-200 rounded-lg text-xs font-semibold text-slate-700 transition-all disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
                >
                  Last
                </button>
              </div>
            </div>
          </div>
        )}
      </div>}

      {/* Class attendance dialog: who attended one class, with the controls to correct it */}
      {selectedSession && createPortal((
        <div className="fixed inset-0 z-[9999] flex items-center justify-center p-3 sm:p-4" role="presentation">
          <div className="absolute inset-0 bg-slate-900/40 backdrop-blur-sm" onClick={closeAttendanceModal} />

          <div
            ref={attendanceDialogRef}
            role="dialog"
            aria-modal="true"
            aria-labelledby="attendance-audit-title"
            tabIndex={-1}
            className="relative z-10 flex max-h-[88vh] w-full max-w-4xl flex-col overflow-hidden rounded-3xl border border-slate-200 bg-white shadow-2xl outline-none animate-in zoom-in-95 duration-150 dark:border-slate-700 dark:bg-slate-900"
          >
            <div className="flex items-start gap-3 border-b border-slate-100 px-5 py-4 dark:border-slate-800 sm:px-6">
              <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-blue-50 text-brand-blue dark:bg-blue-500/10">
                <UserCheck className="h-5 w-5" />
              </span>
              <div className="min-w-0 flex-1">
                <h3 id="attendance-audit-title" className="text-base font-bold text-slate-900 dark:text-white">Class attendance</h3>
                <p className="mt-0.5 truncate text-xs text-slate-500 dark:text-slate-400">
                  {selectedSession.course_code} · {selectedSession.course_name} · {groupName(selectedSession.class_group)}
                </p>
                <div className="mt-2 flex flex-wrap items-center gap-1.5 text-[11px]">
                  <span className="inline-flex h-6 items-center gap-1.5 rounded-full bg-slate-100 px-2.5 font-semibold text-slate-700 dark:bg-slate-800 dark:text-slate-200">
                    <CalendarDays className="h-3.5 w-3.5 text-brand-blue" />
                    {classTime(selectedSession)}
                  </span>
                  <span className="inline-flex h-6 items-center rounded-full border border-slate-200 px-2.5 font-semibold text-slate-600 dark:border-slate-700 dark:text-slate-300">{selectedSession.status || 'Closed'}</span>
                </div>
              </div>
              <button
                type="button"
                onClick={closeAttendanceModal}
                aria-label="Close audit panel"
                className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl text-slate-400 transition-colors hover:bg-slate-100 hover:text-slate-700 cursor-pointer dark:hover:bg-slate-800 dark:hover:text-white"
              >
                <X className="h-4.5 w-4.5" />
              </button>
            </div>

            <div className="flex min-h-0 flex-1 flex-col gap-4 px-5 py-4 sm:px-6">
              <p className="flex items-center gap-2 rounded-xl bg-slate-50 px-3 py-2.5 text-xs text-slate-600 dark:bg-slate-800/60 dark:text-slate-300">
                <Info className="h-4 w-4 shrink-0 text-brand-blue" />
                Times are Malaysia time, and every change you make is kept in Audit Logs.
              </p>

              <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
                <div role="group" aria-label="Show students" className="flex flex-wrap items-center gap-1 rounded-xl bg-slate-100/80 p-1 dark:bg-slate-800/70">
                  {([
                    ['all', 'All', attendanceList.length, 'text-slate-800'],
                    ['present', 'Present', attendanceList.filter(r => r.status === 'present').length, 'text-emerald-700'],
                    ['absent', 'Absent', attendanceList.filter(r => r.status === 'absent').length, 'text-rose-700'],
                    ['leave', 'Leave', attendanceList.filter(r => r.status === 'leave' || r.status.startsWith('mc_')).length, 'text-slate-800'],
                    ['unmarked', 'Unrecorded', attendanceList.filter(r => r.status === 'unmarked').length, 'text-amber-700'],
                  ] as const).map(([value, label, count, tone]) => (
                    <button key={value} type="button" aria-pressed={modalStatusFilter === value} onClick={() => setModalStatusFilter(value)}
                      className={`h-8 rounded-lg px-3 text-xs font-semibold transition-all cursor-pointer ${modalStatusFilter === value ? `bg-white shadow-sm ${tone} dark:bg-slate-900` : 'text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-white'}`}>
                      {label} ({count})
                    </button>
                  ))}
                </div>
                <div className="relative w-full lg:w-64">
                  <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-slate-400" />
                  <TextInput showCounter={false}
                    type="search"
                    aria-label="Search students"
                    placeholder="Search name or student ID"
                    value={studentSearchQuery}
                    onChange={(e) => setStudentSearchQuery(e.target.value)}
                    className="h-10 w-full rounded-xl border border-slate-200 bg-slate-50 pl-9 pr-3 text-xs text-slate-800 placeholder:text-slate-400 focus:border-brand-blue focus:outline-none focus:ring-2 focus:ring-brand-blue/20 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-100"
                  />
                </div>
              </div>

              <div className="min-h-0 flex-1 overflow-auto rounded-2xl border border-slate-200 dark:border-slate-800">
                {modalLoading ? (
                  <div className="py-12 flex flex-col items-center justify-center text-slate-400 gap-3 font-sans text-xs" aria-live="polite">
                    <InfinityLoop className="h-14 w-20 text-brand-blue" />
                    <span className="font-semibold">Loading attendance…</span>
                  </div>
                ) : modalError ? (
                  <div role="alert" className="p-4 text-center text-danger-red font-sans text-xs bg-danger-red-light">
                    {modalError}
                  </div>
                ) : filteredAttendance.length === 0 ? (
                  <div className="py-12 text-center text-slate-400 font-sans text-xs">
                    No students match.
                  </div>
                ) : (
                  <table className="w-full min-w-[720px] text-left border-collapse font-sans text-xs">
                    <thead className="sticky top-0 z-10 bg-slate-50 text-[10.5px] font-semibold uppercase tracking-[0.06em] text-slate-500 dark:bg-slate-800 dark:text-slate-400">
                      <tr>
                        <th className="py-3 pl-4 pr-3">Student</th>
                        <th className="px-3 py-3">Time recorded</th>
                        <th className="px-3 py-3 text-center">Campus Wi‑Fi</th>
                        <th className="px-3 py-3 text-center">Face check</th>
                        <th className="px-3 py-3 text-center">Status</th>
                        <th className="py-3 pl-3 pr-4 text-right"><span className="sr-only">Change</span></th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                      {filteredAttendance.map((record) => {
                        // The server only accepts edits on an open or held class (domain/attendance.py require_editable_class).
                        const locked = !!selectedSession.class_status && !['open', 'completed'].includes(selectedSession.class_status);
                        const isSubmitting = submittingStudentId === record.student_id;
                        const present = record.status === 'present';
                        const check = (passed: boolean, type: 'wifi' | 'liveness', Icon: React.ElementType, yes: string) => !present
                          ? <span className="text-slate-300 dark:text-slate-600" title="Only checked for present students">—</span>
                          : <button type="button" onClick={() => handleToggleOverride(record, type)} disabled={isSubmitting || locked}
                              title={passed ? 'Click to mark as not checked' : 'Click to mark as checked'}
                              className={`inline-flex h-7 w-24 items-center justify-center gap-1 rounded-full border text-[10.5px] font-semibold transition-colors cursor-pointer disabled:cursor-wait ${passed
                                ? 'border-emerald-200 bg-emerald-50 text-emerald-700 hover:bg-emerald-100'
                                : 'attendance-pill-amber border-amber-200 bg-amber-50 text-amber-700 hover:bg-amber-100'}`}>
                              <Icon className="h-3 w-3 shrink-0" />{passed ? yes : 'Skipped'}
                            </button>;
                        return (
                          <tr key={record.student_id} className="transition-colors hover:bg-slate-50/60 dark:hover:bg-slate-800/40">
                            <td className="py-3 pl-4 pr-3">
                              <span className="block font-semibold text-slate-800 dark:text-slate-100">{record.student_name}</span>
                              <span className="mt-0.5 block font-mono text-[10.5px] text-slate-400">{record.student_code}</span>
                            </td>
                            <td className="px-3 py-3">
                              {record.marked_at ? <WhenCell value={record.marked_at} /> : <span className="block font-semibold text-slate-500">Not marked</span>}
                              <span className="mt-0.5 block text-[10.5px] text-slate-400">{attendanceSource(record.status, record.method)}</span>
                            </td>
                            <td className="px-3 py-3 text-center">{check(record.wifi_verified, 'wifi', Wifi, 'Verified')}</td>
                            <td className="px-3 py-3 text-center">{check(record.liveness_passed, 'liveness', User, 'Passed')}</td>
                            <td className="px-3 py-3 text-center">
                              {present ? (
                                <span className="inline-flex h-7 w-24 items-center justify-center gap-1 rounded-full border border-emerald-200 bg-emerald-50 text-[10.5px] font-bold text-emerald-700">
                                  <CheckCircle className="h-3 w-3" /> Present
                                </span>
                              ) : record.status === 'leave' || record.status.startsWith('mc_') ? (
                                <span className="inline-flex h-7 w-24 items-center justify-center rounded-full border border-slate-200 bg-slate-100 text-[10.5px] font-bold text-slate-600">
                                  {record.status === 'leave' ? 'On Leave' : record.status.replace('mc_', 'MC ').replace('_', ' ')}
                                </span>
                              ) : record.status === 'unmarked' ? (
                                <span title="No attendance recorded yet" className="attendance-pill-amber inline-flex h-7 w-24 items-center justify-center rounded-full border border-amber-200 bg-amber-50 text-[10.5px] font-bold text-amber-700">Unrecorded</span>
                              ) : (
                                <span className="attendance-pill-rose inline-flex h-7 w-24 items-center justify-center gap-1 rounded-full border border-rose-200 bg-rose-50 text-[10.5px] font-bold text-rose-700">
                                  <XCircle className="h-3 w-3" /> Absent
                                </span>
                              )}
                            </td>
                            <td className="py-3 pl-3 pr-4 text-right">
                              <button
                                type="button"
                                onClick={() => handleToggleStatus(record)}
                                disabled={isSubmitting || locked}
                                title={locked ? 'Attendance can only be changed for an open or completed class' : undefined}
                                className={`inline-flex h-8 w-28 items-center justify-center whitespace-nowrap rounded-lg border text-[11px] font-bold transition-colors cursor-pointer disabled:cursor-wait disabled:opacity-60 ${present
                                  ? 'attendance-mark-absent border-rose-200 bg-white text-rose-600 hover:bg-rose-50 dark:bg-slate-900'
                                  : 'attendance-mark-present border-emerald-600 bg-emerald-600 text-white hover:bg-emerald-700'}`}
                              >
                                {isSubmitting ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : present ? 'Mark Absent' : 'Mark Present'}
                              </button>
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                )}
              </div>
            </div>

            <div className="flex justify-end border-t border-slate-100 px-5 py-3 dark:border-slate-800 sm:px-6">
              <button
                type="button"
                onClick={closeAttendanceModal}
                className="uipro-button uipro-button-secondary h-10 px-5 text-xs cursor-pointer"
              >
                Close
              </button>
            </div>
          </div>
        </div>
      ), document.body)}
    </div>
  );
};
