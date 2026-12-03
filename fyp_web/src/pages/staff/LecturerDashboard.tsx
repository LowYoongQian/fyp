import { FloatingPanel } from '../../components/FloatingPanel';
import React, { useState, useEffect, useRef } from 'react';
import Swal from 'sweetalert2';
import { useAuth } from '../../context/AuthContext';
import { apiService } from '../../services/api';
import { useLiveRefresh } from '../../hooks/useLiveRefresh';
import { useNotificationListRecord } from '../../hooks/useNotificationRecord';
import { useOpenRecord } from '../../hooks/useOpenRecord';
import { AnnouncementDetailsDialog } from '../../components/AnnouncementDetailsDialog';
import { CardOpenButton } from '../../components/CardOpenButton';
import { relativeTime } from '../../utils/announcementMeta';
import { isLiveConnected, subscribeLive } from '../../services/liveUpdates';
import { swalConfirm, swalError, swalSuccess } from '../../utils/swal';
import { ShimmerTableRows } from '../../components/Shimmer';
import { readRecentStaffPages, STAFF_PAGE_LINKS, type StaffPageId } from '../../utils/staffRecentPages';
import type {
  Course,
  ActiveSession,
  SessionAttendanceDetail,
  Announcement,
  LecturerDashboardSummary,
  TodayClass,
} from '../../services/api';
import {
  Play,
  Wifi,
  RefreshCw,
  Layers,
  ShieldCheck,
  HelpCircle,
  ChevronDown,
  User,
  BookOpen,
  Calendar,
  Sparkles,
  Bell,
  ChevronRight,
  Flag,
  Mail,
  Check,
  Clock,
  AlertTriangle,
} from 'lucide-react';

interface LecturerDashboardProps {
  onNavigate?: (page: StaffPageId) => void;
}

const CAMPUS_TIME_ZONE = 'Asia/Kuala_Lumpur';

type ScheduleStatus = { canStart: boolean; displayText: string; subText: string; isWithinOneHour: boolean; remaining?: string };

const getCampusClock = (date: Date) => {
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: CAMPUS_TIME_ZONE,
    weekday: 'long',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  }).formatToParts(date);
  const value = (type: Intl.DateTimeFormatPartTypes) => parts.find(part => part.type === type)?.value ?? '';
  return { day: value('weekday'), minutes: Number(value('hour')) * 60 + Number(value('minute')) };
};

const parseScheduleTimeToMinutes = (value?: string | null): number | null => {
  const match = value?.trim().match(/^([01]\d|2[0-3]):([0-5]\d)$/);
  return match ? Number(match[1]) * 60 + Number(match[2]) : null;
};

const LocalClock: React.FC = () => {
  const [now, setNow] = useState(() => new Date());

  useEffect(() => {
    const timer = window.setInterval(() => setNow(new Date()), 1000);
    return () => window.clearInterval(timer);
  }, []);

  const time = now.toLocaleTimeString(undefined, {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  });
  const date = now.toLocaleDateString(undefined, {
    weekday: 'long',
    day: 'numeric',
    month: 'long',
    year: 'numeric',
  });
  const timeZone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'Local device time';

  return (
    <section
      aria-label={`Local time ${time}, ${date}, ${timeZone}`}
      className="overflow-hidden rounded-2xl border border-blue-100 bg-gradient-to-br from-blue-50 via-white to-slate-50 shadow-xs dark:border-slate-700 dark:from-slate-800 dark:via-slate-900 dark:to-slate-950"
    >
      <div className="flex flex-col gap-3 px-4 py-3.5 sm:flex-row sm:items-center sm:justify-between sm:px-5">
        <div className="flex items-center gap-3">
          <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-white text-brand-blue shadow-sm ring-1 ring-blue-100 dark:bg-slate-900 dark:text-sky-400 dark:ring-slate-700">
            <Clock className="h-4.5 w-4.5" />
          </div>
          <div>
            <p className="text-[10px] font-extrabold uppercase tracking-[0.16em] text-slate-500 dark:text-slate-400">Time</p>
            <p className="mt-0.5 text-[10px] font-medium text-slate-500 dark:text-slate-400">{date}</p>
          </div>
        </div>
        <div className="sm:text-right">
          <time dateTime={now.toISOString()} className="block font-mono text-3xl font-black tabular-nums leading-none tracking-tight text-slate-900 dark:text-white sm:text-[2rem]">
            {time}
          </time>
          <p className="mt-1.5 text-[9px] font-bold uppercase tracking-wider text-brand-blue dark:text-sky-400">{timeZone}</p>
        </div>
      </div>
    </section>
  );
};

export const LecturerDashboard: React.FC<LecturerDashboardProps> = ({ onNavigate }) => {
  const { user } = useAuth();
  const [courses, setCourses] = useState<Course[]>([]);
  const [activeSessions, setActiveSessions] = useState<ActiveSession[]>([]);
  const [todayClasses, setTodayClasses] = useState<TodayClass[]>([]);
  const [classesNeedingAttention, setClassesNeedingAttention] = useState<TodayClass[]>([]);
  const [classActionId, setClassActionId] = useState<string | null>(null);
  const [dashboardSummary, setDashboardSummary] = useState<LecturerDashboardSummary | null>(null);
  const [summaryLoading, setSummaryLoading] = useState(true);
  const [overviewLoading, setOverviewLoading] = useState(true);
  
  // Create Session Form
  const [selectedCourseId, setSelectedCourseId] = useState<string>('');
  const [classGroup, setClassGroup] = useState<string>('');
  const [creating, setCreating] = useState(false);
  const [creationError, setCreationError] = useState<string | null>(null);
  const [renderKey, setRenderKey] = useState<number>(0);
  const [scheduleNow, setScheduleNow] = useState(() => new Date());
  const triggerReRender = () => setRenderKey(prev => prev + 1);

  useEffect(() => {
    const timer = window.setInterval(() => setScheduleNow(new Date()), 30_000);
    return () => window.clearInterval(timer);
  }, []);

  const courseDropdownRef = useRef<HTMLDivElement>(null);
  const groupDropdownRef = useRef<HTMLDivElement>(null);

  const [isCourseOpen, setIsCourseOpen] = useState(false);
  const [isGroupOpen, setIsGroupOpen] = useState(false);

  useEffect(() => {
    const handleClickOutside = (e: MouseEvent) => {
      if (courseDropdownRef.current && !courseDropdownRef.current.contains(e.target as Node)) {
        setIsCourseOpen(false);
      }
      if (groupDropdownRef.current && !groupDropdownRef.current.contains(e.target as Node)) {
        setIsGroupOpen(false);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, []);

  // Live Monitoring Session
  const [monitoredSessionId, setMonitoredSessionId] = useState<number | string | null>(null);
  const [attendanceData, setAttendanceData] = useState<SessionAttendanceDetail | null>(null);
  const [loadingAttendance, setLoadingAttendance] = useState(false);
  const [attendanceError, setAttendanceError] = useState<string | null>(null);
  const [realAnnouncements, setRealAnnouncements] = useState<Announcement[]>([]);

  const pollingRef = useRef<any>(null);
  const unsubscribeMonitor = useRef<(() => void) | null>(null);

  useLiveRefresh(async () => {
    const [active, summary, today, attention] = await Promise.all([apiService.getActiveSessions(), apiService.getLecturerDashboardSummary(), apiService.getTodayClasses(), apiService.getClassesNeedingAttention()]);
    setActiveSessions(active); setDashboardSummary(summary); setTodayClasses(today); setClassesNeedingAttention(attention);
  }, ['sessions', 'attendance', 'timetable'], String(user?.user_id));
  useLiveRefresh(async () => {
    setCourses(await apiService.getCourses());
  }, ['timetable'], String(user?.user_id));
  useLiveRefresh(async () => setRealAnnouncements(await apiService.lecturerGetAnnouncements()), ['notices'], String(user?.user_id));
  useNotificationListRecord({ tab: 'dashboard', kinds: ['announcement'], ids: realAnnouncements.map(item => String(item.id)), ready: !overviewLoading, dataVersion: realAnnouncements });

  const getCourseIdentifier = (c: Course): string => {
    if (!c) return '';
    if (c.id !== undefined && c.id !== null && String(c.id).trim() !== '') return String(c.id).trim();
    if (c.course_id !== undefined && c.course_id !== null && String(c.course_id).trim() !== '') return String(c.course_id).trim();
    if (c.course_code && String(c.course_code).trim() !== '') return String(c.course_code).trim();
    return '';
  };

  // Start form: the groups of the caller's own classes of this course today (the lecture is "All"), never enrolment groups.
  const groupOrder = (g: string) => (g === 'All' ? 0 : parseInt(g.replace(/\D/g, '')) || 99);
  const groupsForCourse = (courseId: string): string[] => Array.from(new Set(todayClasses
    .filter(lesson => String(lesson.course_id) === String(courseId) && lesson.role !== 'Replacement' && lesson.class_group)
    .map(lesson => lesson.class_group as string))).sort((a, b) => groupOrder(a) - groupOrder(b));
  /** Default group: the class that can still be opened soonest, else the first of the caller's groups. */
  const defaultGroupFor = (courseId: string) => {
    const mine = todayClasses.filter(lesson => String(lesson.course_id) === String(courseId) && lesson.role !== 'Replacement' && lesson.class_group);
    const next = mine.find(lesson => ['scheduled', 'needs_attention'].includes(lesson.status ?? '') && lesson.scheduled_end
      && new Date(lesson.scheduled_end).getTime() > Date.now());
    return next?.class_group || groupsForCourse(courseId)[0] || '';
  };

  // Load initial data
  useEffect(() => {
    loadInitialData();

    return () => {
      stopPolling();
    };
  }, []);

  const loadInitialData = async () => {
    setSummaryLoading(true);

    const coursesRequest = apiService.getCourses()
      .then((coursesList) => {
        setCourses(coursesList);
        return coursesList;
      })
      .catch((err) => {
        console.error('Failed to load lecturer courses:', err);
        return [] as Course[];
      });

    const announcementsRequest = apiService.lecturerGetAnnouncements()
      .then(setRealAnnouncements)
      .catch((err) => console.error('Failed to load lecturer announcements:', err));

    const summaryRequest = apiService.getLecturerDashboardSummary()
      .then(setDashboardSummary)
      .catch((err) => console.error('Failed to load lecturer dashboard summary:', err))
      .finally(() => setSummaryLoading(false));

    const todayClassesRequest = apiService.getTodayClasses()
      .then(setTodayClasses)
      .catch((err) => console.error('Failed to load today classes:', err));

    const attentionRequest = apiService.getClassesNeedingAttention()
      .then(setClassesNeedingAttention)
      .catch((err) => console.error('Failed to load classes needing review:', err));

    const coursesList = await coursesRequest;
    await Promise.allSettled([
      announcementsRequest,
      summaryRequest,
      todayClassesRequest,
      attentionRequest,
      fetchActiveSessions(coursesList),
    ]);
    setOverviewLoading(false);
  };

  const refreshClassOverview = async () => {
    const [today, attention] = await Promise.all([
      apiService.getTodayClasses(),
      apiService.getClassesNeedingAttention(),
    ]);
    setTodayClasses(today);
    setClassesNeedingAttention(attention);
    await fetchActiveSessions();
  };

  // Class actions on one exact class (the same endpoints and per-status choices as the staff app): open, cancel (then offer a
  // replacement), mark held, arrange a replacement. The server decides responsibility, timing and status; its message is shown.
  const runClassAction = async (lesson: TodayClass, action: () => Promise<unknown>, failTitle: string) => {
    setClassActionId(String(lesson.id));
    try {
      await action();
      return true;
    } catch (err) {
      const failure = err as { response?: { data?: { detail?: string } }; message?: string };
      await swalError(failTitle, failure.response?.data?.detail || failure.message || 'Please try again.');
      return false;
    } finally {
      setClassActionId(null);
      void refreshClassOverview().catch(error => console.error('Error refreshing classes:', error));
    }
  };

  const openClassRow = async (lesson: TodayClass) => {
    if (await runClassAction(lesson, async () => handleStartMonitor((await apiService.openTodayClass(lesson.id)).id), 'Could not open class')) {
      void swalSuccess('Class opened', 'Sign-in follows the scheduled class time.');
    }
  };

  const markClassHeldRow = async (lesson: TodayClass) => {
    if (!await swalConfirm('Mark class as held', `${lesson.course_code}: confirm this class took place although attendance was not opened.`, 'Class held')) return;
    if (await runClassAction(lesson, () => apiService.markClassHeld(lesson.id), 'Could not mark class as held')) {
      void swalSuccess('Class marked as held');
    }
  };

  const arrangeReplacementRow = async (lesson: TodayClass) => {
    const result = await Swal.fire({
      title: 'Arrange replacement class',
      html: `
        <div class="grid gap-3 text-left">
          <label class="text-sm">Start<input id="replacement-start" type="datetime-local" class="swal2-input !m-0 !w-full" /></label>
          <label class="text-sm">End<input id="replacement-end" type="datetime-local" class="swal2-input !m-0 !w-full" /></label>
          <label class="text-sm">Room<input id="replacement-room" class="swal2-input !m-0 !w-full" maxlength="200" /></label>
        </div>`,
      showCancelButton: true,
      confirmButtonText: 'Arrange class',
      preConfirm: () => {
        const start = (document.getElementById('replacement-start') as HTMLInputElement).value;
        const end = (document.getElementById('replacement-end') as HTMLInputElement).value;
        const room = (document.getElementById('replacement-room') as HTMLInputElement).value.trim();
        if (!start || !end || !room || new Date(end) <= new Date(start)) {
          Swal.showValidationMessage('Enter a valid start, end and room.');
          return false;
        }
        // Device time, as in the staff app (both assume the device is set to campus time).
        return { scheduled_start: new Date(start).toISOString(), scheduled_end: new Date(end).toISOString(), room };
      },
    });
    if (!result.isConfirmed || !result.value) return;
    if (await runClassAction(lesson, () => apiService.arrangeReplacementClass(lesson.id, result.value), 'Could not arrange replacement')) {
      void swalSuccess('Replacement arranged', 'Students and administrators were notified.');
    }
  };

  const cancelClassRow = async (lesson: TodayClass) => {
    const result = await Swal.fire({
      title: 'Cancel class',
      input: 'textarea',
      inputLabel: `${lesson.course_code} cancellation reason`,
      inputPlaceholder: 'Reason for cancellation',
      inputAttributes: { maxlength: '1000' },
      showCancelButton: true,
      confirmButtonText: 'Cancel class',
      cancelButtonText: 'Keep class',
      confirmButtonColor: '#dc2626',
      inputValidator: value => value.trim().length < 3 ? 'Enter at least 3 characters.' : undefined,
    });
    if (!result.isConfirmed) return;
    if (await runClassAction(lesson, () => apiService.cancelClass(lesson.id, result.value.trim()), 'Could not cancel class')
        && await swalConfirm('Class cancelled', 'Add a replacement class now?', 'Add replacement')) {
      await arrangeReplacementRow(lesson);
    }
  };

  const classTypeName = (lesson: TodayClass) => ({ Lecture: 'Lecture', Tutor: 'Tutorial', Practical: 'Practical', Replacement: 'Replacement' } as Record<string, string>)[lesson.role || ''] || lesson.role || 'Class';
  const actionButton = 'inline-flex h-8 shrink-0 items-center justify-center rounded-lg border px-2.5 text-[9px] font-extrabold transition-colors disabled:opacity-50';
  const classActions = (lesson: TodayClass) => {
    const busy = classActionId === String(lesson.id);
    return (
      <div className="flex shrink-0 flex-wrap justify-end gap-1.5">
        {lesson.status === 'scheduled' && (
          <button disabled={busy} onClick={() => openClassRow(lesson)} className={`${actionButton} border-brand-blue bg-brand-blue text-white hover:bg-brand-blue/90`}>Open</button>
        )}
        {lesson.status === 'needs_attention' && (
          <button disabled={busy} onClick={() => markClassHeldRow(lesson)} className={`${actionButton} border-emerald-200 bg-emerald-50 text-emerald-700 hover:bg-emerald-100`}>Held</button>
        )}
        {(lesson.status === 'scheduled' || lesson.status === 'needs_attention') && (
          <button disabled={busy} onClick={() => cancelClassRow(lesson)} className={`${actionButton} border-rose-200 bg-white text-rose-600 hover:bg-rose-50`}>Cancel</button>
        )}
        {lesson.status === 'cancelled' && (
          <button disabled={busy} onClick={() => arrangeReplacementRow(lesson)} className={`${actionButton} border-brand-blue/20 bg-brand-blue-light/30 text-brand-blue hover:bg-brand-blue-light/60`}>Replace</button>
        )}
        {(lesson.status === 'open' || lesson.status === 'completed') && (
          <button onClick={() => lesson.status === 'open' ? handleStartMonitor(lesson.id) : onNavigate?.('attendance')} className={`${actionButton} border-brand-blue/20 bg-brand-blue-light/30 text-brand-blue hover:bg-brand-blue-light/60`}>View</button>
        )}
      </div>
    );
  };

  const fetchActiveSessions = async (coursesList?: Course[]) => {
    try {
      const data = await apiService.getActiveSessions();
      const listToUse = coursesList || courses;
      const detailed = data.map((s: any) => {
        const c = listToUse.find(course => String(course.id) === String(s.course_id));
        return {
          ...s,
          course_name: c ? c.course_name : 'Unknown Course',
          course_code: c ? c.course_code : 'N/A'
        };
      });
      setActiveSessions(detailed);
    } catch (err: any) {
      console.error("Error fetching active sessions:", err);
    }
  };
  const handleCreateSession = async (e: React.FormEvent) => {
    e.preventDefault();
    setCreating(true);
    setCreationError(null);
    try {
      if (!selectedCourseId) throw new Error('Please select a subject course');
      if (!classGroup) throw new Error('Please select a class allocation group');
      // Open the exact class shown above (the caller's own Today row for this course and group), never "whichever class of the
      // group the timetable lists first": a Tutorial and a Practical of one group are different classes.
      const course = courses.find(c => String(c.id) === String(selectedCourseId));
      const lesson = course ? todayClassFor(course) : undefined;
      if (!lesson) throw new Error(classGroup === 'All' ? 'You have no lecture of this course to open today.' : `You have no Group ${classGroup.replace('G', '')} class of this course to open today.`);
      const response = await apiService.openTodayClass(lesson.id);
      handleStartMonitor(response.id);
      void swalSuccess('Session Opened', 'Attendance window is now live for students.');
      // The session is open: the lists refresh behind the message, and a slow or failed refresh never reports the opening as failed.
      void refreshClassOverview().catch(err => console.error('Error refreshing classes:', err));
      apiService.getLecturerDashboardSummary().then(setDashboardSummary, err => console.error('Error refreshing summary:', err));
    } catch (err: any) {
      console.error(err);
      setCreationError(err.response?.data?.detail || err.message || 'Failed to open class session.');
    } finally {
      setCreating(false);
    }
  };

  const campusTime = (iso?: string | null) => iso
    ? new Intl.DateTimeFormat('en-GB', { timeZone: CAMPUS_TIME_ZONE, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(new Date(iso))
    : '';

  /** The selected group's class today from the live Today list (the lecture when the group is "All"); the next one still to end, if several. */
  const todayClassFor = (course: Course) => {
    const mine = todayClasses.filter(lesson => String(lesson.course_id) === String(course.id) && lesson.class_group === classGroup
      && lesson.role !== 'Replacement' && lesson.scheduled_start && lesson.scheduled_end);
    const notEnded = mine.filter(lesson => new Date(lesson.scheduled_end!).getTime() > scheduleNow.getTime());
    return notEnded.find(lesson => ['scheduled', 'needs_attention'].includes(lesson.status ?? '')) ?? notEnded[0] ?? mine[mine.length - 1];
  };

  const checkScheduleStatus = (course?: Course): ScheduleStatus => {
    if (!course) {
      return {
        canStart: false,
        displayText: 'No subject course selected',
        subText: 'Select a course above to view scheduled class time.',
        isWithinOneHour: false,
      };
    }

    const term = course.semester;
    const campusDay = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Kuala_Lumpur', year: 'numeric', month: '2-digit', day: '2-digit' }).format(scheduleNow);
    if (term && (campusDay < term.start_date || campusDay > term.end_date)) {
      return { canStart: false, displayText: term.name,
        subText: `Semester runs ${term.start_date} – ${term.end_date}; attendance is closed outside these dates.`, isWithinOneHour: false };
    }
    // The selected group's own class today (or the lecture for "All") decides; the course only carries its lecture's slot.
    const lesson = classGroup ? todayClassFor(course) : undefined;
    if (lesson) {
      const start = new Date(lesson.scheduled_start!).getTime(), end = new Date(lesson.scheduled_end!).getTime(), now = scheduleNow.getTime();
      const displayText = `Today ${campusTime(lesson.scheduled_start)} - ${campusTime(lesson.scheduled_end)} | ${lesson.room ? `Room: ${lesson.room}` : 'Room TBA'}`;
      const closed = (subText: string): ScheduleStatus => ({ canStart: false, displayText, subText, isWithinOneHour: false, remaining: '' });
      if (lesson.status === 'open') return closed('Attendance is already open for this class.');
      if (lesson.status === 'cancelled') return closed('This class was cancelled for today.');
      if (lesson.status === 'completed' || now >= end) return closed('This class has ended for today.');
      const minutes = Math.ceil((start - now) / 60000);
      if (minutes <= 0) return { canStart: true, displayText, subText: 'Class window is currently active.', isWithinOneHour: true };
      if (minutes <= 60) return { canStart: true, displayText, subText: `Upcoming: Starts in ${minutes} minutes`, isWithinOneHour: true };
      return { canStart: false, displayText, subText: 'Scheduled today. Opening unlocks 1h before start.', isWithinOneHour: false,
        remaining: `Time Remaining: Starts in ${Math.floor(minutes / 60)}h ${minutes % 60}m` };
    }
    if (classGroup && classGroup !== 'All') {
      return { canStart: false, displayText: `No Group ${classGroup.replace('G', '')} class today`,
        subText: "Opening unlocks 1h before this group's class on its day.", isWithinOneHour: false, remaining: '' };
    }

    const { schedule_day, schedule_start, schedule_end, schedule_room } = course;
    const roomStr = schedule_room ? `Room: ${schedule_room}` : 'Room TBA';

    if (!schedule_start) {
      return {
        canStart: true,
        displayText: `Flexible Schedule | ${roomStr}`,
        subText: 'No fixed timetable assigned. Ready to launch.',
        isWithinOneHour: true,
      };
    }

    const { day: currentDayName, minutes: currentMinutes } = getCampusClock(scheduleNow);
    const startMinutes = parseScheduleTimeToMinutes(schedule_start);
    const endMinutes = parseScheduleTimeToMinutes(schedule_end);

    const formattedDay = schedule_day ? (schedule_day.charAt(0).toUpperCase() + schedule_day.slice(1).toLowerCase()) : 'Today';
    const isSameDay = !schedule_day || formattedDay.toLowerCase() === currentDayName.toLowerCase();

    if (isSameDay && startMinutes !== null) {
      const diffMinutes = startMinutes - currentMinutes;

      if (currentMinutes >= startMinutes && (endMinutes === null || currentMinutes <= endMinutes + 30)) {
        return {
          canStart: true,
          displayText: `${formattedDay} ${schedule_start} - ${schedule_end || ''} | ${roomStr}`,
          subText: 'Class window is currently active.',
          isWithinOneHour: true,
        };
      }

      if (diffMinutes > 0 && diffMinutes <= 60) {
        return {
          canStart: true,
          displayText: `${formattedDay} ${schedule_start} - ${schedule_end || ''} | ${roomStr}`,
          subText: `Upcoming: Starts in ${diffMinutes} minutes`,
          isWithinOneHour: true,
        };
      }

      if (diffMinutes > 60) {
        const hoursLeft = (diffMinutes / 60).toFixed(1);
        return {
          canStart: false,
          displayText: `${formattedDay} ${schedule_start} - ${schedule_end || ''} | ${roomStr}`,
          subText: `Scheduled today in ${hoursLeft} hours. Unlocks 1 hour before class.`,
          isWithinOneHour: false,
        };
      }
    }

    return {
      canStart: false,
      displayText: `${formattedDay} ${schedule_start}${schedule_end ? ` - ${schedule_end}` : ''} | ${roomStr}`,
      subText: `Class is scheduled for ${formattedDay}. Opening unlocks 1h before start.`,
      isWithinOneHour: false,
    };
  };

  const startPolling = (sessionId: number | string) => {
    stopPolling();
    let last = 0;   // tick() below sets it at once
    const tick = async () => {
      last = Date.now();
      try {
        const data = await apiService.getSessionAttendance(sessionId);
        setAttendanceData(data);
      } catch (err) {
        console.error("Polling attendance failed", err);
      }
    };

    tick();
    unsubscribeMonitor.current = subscribeLive(['attendance'], () => { void tick(); });
    pollingRef.current = setInterval(() => {
      if (Date.now() - last >= (isLiveConnected() ? 60000 : 5000)) void tick();
    }, 1000);
  };

  const stopPolling = () => {
    unsubscribeMonitor.current?.();
    unsubscribeMonitor.current = null;
    if (pollingRef.current) {
      clearInterval(pollingRef.current);
      pollingRef.current = null;
    }
  };

  const handleStartMonitor = async (sessionId: number | string) => {
    setLoadingAttendance(true);
    setAttendanceError(null);
    setMonitoredSessionId(sessionId);
    try {
      const data = await apiService.getSessionAttendance(sessionId);
      setAttendanceData(data);
      setLoadingAttendance(false);
      startPolling(sessionId);
    } catch (err: any) {
      console.error(err);
      setAttendanceError(err.response?.data?.detail || 'Failed to load attendance logs.');
      setLoadingAttendance(false);
    }
  };

  const totalCount = attendanceData?.attendance_list.length || 0;

  const noticeView = useOpenRecord(realAnnouncements);
  const announcements = realAnnouncements.map(a => ({
    id: a.id,
    title: a.title,
    body: a.content,
    date: new Date(a.created_at).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' }),
    type: a.publisher || 'ADMIN',
    ago: relativeTime(a.created_at),
    important: a.priority === 'High',
    source: a,
  }));

  const recentShortcuts = user
    ? readRecentStaffPages(user.user_id)
        .map(id => STAFF_PAGE_LINKS.find(page => page.id === id))
        .filter((page): page is (typeof STAFF_PAGE_LINKS)[number] => Boolean(page))
    : [];
  const profile = dashboardSummary?.profile;
  const joinedLabel = profile?.joined_at
    ? new Date(profile.joined_at).toLocaleDateString(undefined, { month: 'long', year: 'numeric' })
    : null;
  return (
    <div className="space-y-6">
      {/* Top Section Row (Profile Card, Stats grid, Shortcuts list) */}
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-6">
        
        {/* Profile Card */}
        <div className="xl:col-span-4 uipro-card bg-gradient-to-br from-blue-50/50 via-white to-white relative overflow-hidden flex flex-col justify-between p-6">
          <div className="absolute top-0 right-0 w-32 h-32 bg-brand-blue/5 rounded-full blur-2xl pointer-events-none" />
          <div className="space-y-4">
            <div className="flex items-center gap-4">
              <div className="w-16 h-16 rounded-2xl bg-brand-blue/10 border border-brand-blue/20 flex items-center justify-center text-brand-blue shadow-inner shrink-0 overflow-hidden">
                {profile?.avatar_url ? (
                  <img src={profile.avatar_url} alt="" className="h-full w-full object-cover" />
                ) : (
                  summaryLoading
                    ? <div className="h-full w-full shimmer-placeholder" />
                    : <User className="h-8 w-8" />
                )}
              </div>
              <div className="min-w-0 flex-1">
                <h3 className="text-lg font-display font-extrabold text-slate-800 leading-tight">
                  {summaryLoading
                    ? <span className="block h-5 w-28 rounded-md shimmer-placeholder" />
                    : profile?.name || 'Profile unavailable'}
                </h3>
                {summaryLoading ? (
                  <span className="mt-2 block h-4 w-16 rounded-md shimmer-placeholder" />
                ) : (
                  <span className="text-[10px] font-bold text-brand-blue bg-brand-blue-light px-2 py-0.5 rounded-md uppercase tracking-wider mt-1 inline-block">
                    {profile?.role || 'Staff'}
                  </span>
                )}
              </div>
            </div>

            <div className="space-y-1.5 pt-2 border-t border-slate-100 text-[10.5px] text-slate-500 font-medium">
              {summaryLoading ? (
                <>
                  <div className="h-3 w-32 rounded shimmer-placeholder" />
                  <div className="h-3 w-44 rounded shimmer-placeholder" />
                  <div className="h-3 w-24 rounded shimmer-placeholder" />
                </>
              ) : (
                <>
              {joinedLabel && (
                <div className="flex items-center gap-2">
                  <Calendar className="h-3.5 w-3.5 text-slate-400 shrink-0" />
                  <span>Joined {joinedLabel}</span>
                </div>
              )}
              <div className="flex items-center gap-2">
                <Mail className="h-3.5 w-3.5 text-slate-400 shrink-0" />
                <span className="truncate">{profile?.email || '—'}</span>
              </div>
              <div className="flex items-center gap-2">
                <ShieldCheck className="h-3.5 w-3.5 text-slate-400 shrink-0" />
                <span>{profile?.staff_id || '—'}</span>
              </div>
                </>
              )}
            </div>
          </div>
        </div>

        {/* Status Metric Cards Grid */}
        <div className="xl:col-span-5 grid grid-cols-2 gap-4">
          <div className="uipro-card bg-white p-5 flex flex-col justify-between hover:translate-y-[-2px] transition-all duration-200">
            <div className="flex items-center justify-between">
              <span className="text-[10px] font-bold text-slate-400 uppercase tracking-wider">Total Enrolled</span>
              <div className="w-8 h-8 rounded-lg bg-emerald-50 text-emerald-600 flex items-center justify-center border border-emerald-100/50">
                <User className="h-4.5 w-4.5" />
              </div>
            </div>
            <div className="mt-3">
              {summaryLoading
                ? <span className="block h-7 w-10 rounded-md shimmer-placeholder" />
                : <span className="text-2xl font-display font-extrabold text-slate-800">{dashboardSummary?.total_enrolled ?? '—'}</span>}
              <p className="text-[9px] text-slate-400 font-semibold mt-1">Unique Students Enrolled</p>
            </div>
          </div>

          <div className="uipro-card bg-white p-5 flex flex-col justify-between hover:translate-y-[-2px] transition-all duration-200">
            <div className="flex items-center justify-between">
              <span className="text-[10px] font-bold text-slate-400 uppercase tracking-wider">Active Sessions</span>
              <div className="w-8 h-8 rounded-lg bg-blue-50 text-blue-600 flex items-center justify-center border border-blue-100/50">
                <Play className="h-4.5 w-4.5" />
              </div>
            </div>
            <div className="mt-3">
              {summaryLoading
                ? <span className="block h-7 w-10 rounded-md shimmer-placeholder" />
                : <span className="text-2xl font-display font-extrabold text-slate-800">{dashboardSummary?.active_sessions ?? '—'}</span>}
              <p className="text-[9px] text-slate-400 font-semibold mt-1">Currently Open Subnets</p>
            </div>
          </div>

          <div className="uipro-card bg-white p-5 flex flex-col justify-between hover:translate-y-[-2px] transition-all duration-200">
            <div className="flex items-center justify-between">
              <span className="text-[10px] font-bold text-slate-400 uppercase tracking-wider">My Courses</span>
              <div className="w-8 h-8 rounded-lg bg-purple-50 text-purple-600 flex items-center justify-center border border-purple-100/50">
                <BookOpen className="h-4.5 w-4.5" />
              </div>
            </div>
            <div className="mt-3">
              {summaryLoading
                ? <span className="block h-7 w-10 rounded-md shimmer-placeholder" />
                : <span className="text-2xl font-display font-extrabold text-slate-800">{dashboardSummary?.my_courses ?? '—'}</span>}
              <p className="text-[9px] text-slate-400 font-semibold mt-1">Assigned Enrolled Roster</p>
            </div>
          </div>

          <div className="uipro-card bg-white p-5 flex flex-col justify-between hover:translate-y-[-2px] transition-all duration-200">
            <div className="flex items-center justify-between">
              <span className="text-[10px] font-bold text-slate-400 uppercase tracking-wider"> Roster Classes</span>
              <div className="w-8 h-8 rounded-lg bg-amber-50 text-amber-600 flex items-center justify-center border border-amber-100/50">
                <Layers className="h-4.5 w-4.5" />
              </div>
            </div>
            <div className="mt-3">
              {summaryLoading
                ? <span className="block h-7 w-10 rounded-md shimmer-placeholder" />
                : <span className="text-2xl font-display font-extrabold text-slate-800">{dashboardSummary?.roster_classes ?? '—'}</span>}
              <p className="text-[9px] text-slate-400 font-semibold mt-1">Lecture & Tutorial Groups</p>
            </div>
          </div>
        </div>

        {/* Shortcuts Card */}
        <div className="xl:col-span-3 uipro-card bg-white p-5">
          <div className="pb-2.5 border-b border-slate-100 mb-3">
            <h4 className="text-[10px] font-bold text-slate-400 uppercase tracking-wider flex items-center gap-1.5">
              <Sparkles className="h-4 w-4 text-brand-blue" />
              Shortcuts
            </h4>
          </div>
          <div className="grid grid-cols-1 gap-2">
            {!user ? (
              Array.from({ length: 3 }).map((_, i) => (
                <div key={`shortcut-skeleton-${i}`} className="h-8 w-full rounded-xl shimmer-placeholder" />
              ))
            ) : recentShortcuts.length > 0 ? recentShortcuts.map(page => (
              <button
                key={page.id}
                type="button"
                onClick={() => onNavigate?.(page.id)}
                className="w-full text-left py-2 px-3 bg-slate-50 border border-slate-200/60 rounded-xl text-[10.5px] font-semibold text-slate-650 hover:bg-brand-blue-light hover:text-brand-blue hover:border-brand-blue/10 transition-all cursor-pointer"
              >
                {page.label}
              </button>
            )) : (
              <p className="py-6 text-center text-[10.5px] font-medium text-slate-400">
                Recent pages appear here.
              </p>
            )}
          </div>
        </div>

      </div>

      {/* Main Grid: Control Panel vs Performance & Active Classes */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6 items-start">
        
        {/* Left Side: Session Actions & Monitoring (Span 2) */}
        <div className="lg:col-span-2 space-y-6">
          
          {/* Active checking monitor panel if monitored session is active */}
          {monitoredSessionId ? (
            <div className="uipro-card space-y-6 relative overflow-hidden bg-white/75">
              
              {/* Panel Header */}
              <div className="flex flex-col sm:flex-row justify-between items-start sm:items-center gap-4 pb-6 border-b border-slate-100">
                <div className="space-y-1.5">
                  <div className="flex items-center gap-2">
                    <span className="w-2.5 h-2.5 bg-success-green rounded-full animate-ping" />
                    <h3 className="text-base font-display font-extrabold text-slate-800">
                      Live Checking Monitor Panel
                    </h3>
                  </div>
                  <p className="text-[11px] text-slate-400">
                    Monitoring Group <strong className="text-slate-700">{attendanceData?.class_group}</strong> ·{' '}
                    <strong className="text-slate-700">{attendanceData?.course_name} ({attendanceData?.course_code})</strong>
                  </p>
                </div>

                <div className="flex items-center gap-3">
                  <span className="text-[10px] font-bold text-success-green bg-success-green/10 border border-success-green/20 px-3 py-1.5 rounded-lg uppercase tracking-wider">
                    Gate Open
                  </span>
                </div>
              </div>

              {loadingAttendance ? (
                <div className="py-6">
                  <ShimmerTableRows rows={4} />
                </div>
              ) : attendanceError ? (
                <div className="p-4 bg-danger-red-light border border-danger-red/10 rounded-xl text-center text-danger-red text-xs">
                  {attendanceError}
                </div>
              ) : (
                <div className="space-y-4">
                  <div className="flex justify-between items-center text-[10px] font-sans uppercase tracking-wider font-semibold">
                    <span className="text-slate-400">Attendee Ledger ({totalCount} enrolled)</span>
                    <span className="text-slate-400 flex items-center gap-1.5 font-bold">
                      <RefreshCw className="h-3 w-3 animate-spin text-success-green" />
                      Auto-syncing every 5s
                    </span>
                  </div>

                  {/* Student Cards Grid */}
                  <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                    {attendanceData?.attendance_list.map((student) => {
                      const isPresent = student.status === 'present';
                      return (
                        <div
                          key={student.student_id}
                          className={`p-4 rounded-xl border transition-all space-y-3 relative overflow-hidden group ${
                            isPresent
                              ? 'bg-success-green-light/40 border-success-green/20 hover:border-success-green/35'
                              : 'bg-slate-50/50 border-slate-100 hover:border-slate-200'
                          }`}
                        >
                          <div className="flex justify-between items-start">
                            <div>
                              <h4 className="text-xs font-bold text-slate-800 leading-none mb-1">{student.student_name}</h4>
                              <span className="text-[9.5px] text-slate-400 font-mono tracking-wide">{student.student_code}</span>
                            </div>
                            <span className={`uipro-badge shrink-0 ${
                              isPresent
                                ? 'uipro-badge-success'
                                : 'uipro-badge-warning'
                            }`}>
                              {isPresent ? 'Present' : 'Absent'}
                            </span>
                          </div>

                          {isPresent && (
                            <div className="grid grid-cols-3 gap-1 bg-white border border-slate-100 p-2 rounded-xl text-[9px] text-slate-500 font-sans uppercase tracking-wider text-center">
                              <div className="flex flex-col items-center gap-1 py-0.5 border-r border-slate-100" title="WiFi subnet checked server-side">
                                <Wifi className="h-3.5 w-3.5 text-success-green" />
                                <span className="scale-90 text-slate-400 font-semibold mt-0.5">WiFi Ok</span>
                              </div>
                              <div className="flex flex-col items-center gap-1 py-0.5 border-r border-slate-100" title="Google ML Kit face mesh pass">
                                <ShieldCheck className="h-3.5 w-3.5 text-success-green" />
                                <span className="scale-90 text-slate-400 font-semibold mt-0.5">Liveness</span>
                              </div>
                              <div className="flex flex-col items-center gap-1 py-0.5" title="Cosine Similarity Score match">
                                <HelpCircle className="h-3.5 w-3.5 text-warning-orange" />
                                <span className="scale-90 text-slate-400 font-semibold mt-0.5">Sim: {student.confidence_score ? Math.round(student.confidence_score * 100) : '0'}%</span>
                              </div>
                            </div>
                          )}

                          <div className="pt-2 border-t border-slate-100 flex justify-between items-center text-[9px] font-sans">
                            <span className="text-slate-400">
                              {student.marked_at ? `Marked: ${new Date(student.marked_at).toLocaleTimeString()}` : 'No record'}
                            </span>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                </div>
              )}
            </div>
          ) : null}

          {/* Open Class Form */}
          <div className="uipro-card bg-white/75 relative flex flex-col justify-between z-10">
            <div className="space-y-4">
              <div className="flex items-center gap-2 pb-3 border-b border-slate-100">
                <div className="p-2 bg-brand-blue-light rounded-xl text-brand-blue shadow-xs">
                  <Play className="h-4 w-4" />
                </div>
                <h3 className="font-sans text-xs font-bold text-slate-700 uppercase tracking-wider">
                  Open Session Window
                </h3>
              </div>

              {creationError && (
                <div className="p-3 bg-danger-red-light border border-danger-red/10 rounded-xl text-[10px] text-danger-red font-mono">
                  {creationError}
                </div>
              )}

              <form key={`session-form-${renderKey}-${selectedCourseId}-${classGroup}`} onSubmit={handleCreateSession} className="space-y-4 font-sans">
                <LocalClock />

                {/* Select Subject Course */}
                <div className="space-y-1.5 relative" ref={courseDropdownRef}>
                  <label className="text-[10px] font-bold text-slate-400 dark:text-slate-400 uppercase tracking-wider">Select Subject Course</label>
                  <div className="relative">
                    <button
                      key={`course-btn-${renderKey}-${selectedCourseId}`}
                      type="button"
                      onClick={() => {
                        setIsCourseOpen(prev => !prev);
                        setIsGroupOpen(false);
                      }}
                      className={`w-full py-2.5 px-4 text-left flex items-center justify-between bg-slate-50 dark:bg-slate-800/90 border rounded-xl text-xs font-semibold text-slate-800 dark:text-slate-100 hover:bg-slate-100/70 dark:hover:bg-slate-700/80 transition-all cursor-pointer ${
                        isCourseOpen ? 'border-brand-blue dark:border-sky-400 ring-2 ring-brand-blue/20 dark:ring-sky-400/20' : 'border-slate-200 dark:border-slate-700'
                      }`}
                    >
                      <span className="truncate font-semibold">
                        {(() => {
                          if (!selectedCourseId) return '-- Select Subject Course --';
                          const matchedCourse = courses.find(c => {
                            const cId = getCourseIdentifier(c);
                            return cId && (
                              cId === selectedCourseId || 
                              String(c.id) === String(selectedCourseId) || 
                              (c.course_id && String(c.course_id) === String(selectedCourseId)) ||
                              c.course_code === selectedCourseId
                            );
                          });
                          if (matchedCourse) {
                            return `${matchedCourse.course_code} - ${matchedCourse.course_name}`;
                          }
                          return selectedCourseId;
                        })()}
                      </span>
                      <ChevronDown className={`h-4 w-4 text-slate-400 dark:text-slate-400 shrink-0 ml-2 transition-transform duration-200 ${isCourseOpen ? 'rotate-180 text-brand-blue dark:text-sky-400' : ''}`} />
                    </button>

                    {isCourseOpen && (
                      <FloatingPanel className="absolute left-0 right-0 mt-1.5 max-h-60 overflow-y-auto bg-white/95 dark:bg-slate-900/95 backdrop-blur-xl border border-slate-200/80 dark:border-slate-700/80 shadow-2xl rounded-2xl p-1.5 z-50 animate-in fade-in zoom-in-95 duration-150">
                        {courses.length === 0 ? (
                          <div className="px-4 py-3 text-xs text-slate-400 dark:text-slate-500 text-center font-medium">No courses available</div>
                        ) : (
                          courses.map((c) => {
                            const cId = getCourseIdentifier(c);
                            const isSelected = cId === selectedCourseId || String(c.id) === String(selectedCourseId) || c.course_code === selectedCourseId;
                            return (
                              <button
                                key={cId || c.course_code}
                                type="button"
                                onClick={() => {
                                  setSelectedCourseId(cId);
                                  setClassGroup(defaultGroupFor(cId));
                                  setIsCourseOpen(false);
                                  triggerReRender();
                                }}
                                className={`group w-full text-left px-3.5 py-2.5 rounded-xl text-xs transition-all flex items-center justify-between cursor-pointer my-0.5 ${
                                  isSelected 
                                    ? 'bg-brand-blue-light dark:bg-sky-500/20 text-brand-blue dark:text-sky-300 font-bold border border-brand-blue/20 dark:border-sky-500/30' 
                                    : 'text-slate-700 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800/80'
                                }`}
                              >
                                <div className="flex flex-col gap-0.5 min-w-0 pr-2">
                                  <span className="font-semibold font-mono text-brand-blue dark:text-sky-400 group-hover:text-brand-blue dark:group-hover:text-sky-300 transition-colors">{c.course_code}</span>
                                  <span className="text-[11px] text-slate-500 dark:text-slate-400 group-hover:text-slate-700 dark:group-hover:text-slate-300 transition-colors truncate">{c.course_name}</span>
                                </div>
                                {isSelected && (
                                  <span className="flex items-center gap-1 text-[10px] bg-brand-blue dark:bg-sky-500 text-white dark:text-slate-900 px-2 py-0.5 rounded-md font-extrabold shadow-xs shrink-0">
                                    <Check className="w-3 h-3 stroke-[3]" />
                                    Selected
                                  </span>
                                )}
                              </button>
                            );
                          })
                        )}
                      </FloatingPanel>
                    )}
                  </div>
                </div>

                {/* Upcoming Class Schedule Display Container */}
                {(() => {
                  const selectedCourse = selectedCourseId ? courses.find(c => {
                    const cId = getCourseIdentifier(c);
                    return cId && (
                      cId === selectedCourseId || 
                      String(c.id) === String(selectedCourseId) || 
                      (c.course_id && String(c.course_id) === String(selectedCourseId)) ||
                      c.course_code === selectedCourseId
                    );
                  }) : undefined;

                  const scheduleStatus = checkScheduleStatus(selectedCourse);

                  return (
                    <div className="p-3.5 bg-slate-50/80 dark:bg-slate-800/80 border border-slate-200/80 dark:border-slate-700/80 rounded-xl space-y-2 transition-all">
                      <div className="flex items-center justify-between">
                        <span className="text-[10px] font-bold text-slate-400 dark:text-slate-400 uppercase tracking-wider flex items-center gap-1.5">
                          <Clock className="w-3.5 h-3.5 text-brand-blue dark:text-sky-400" />
                          Upcoming Class Schedule
                        </span>
                        {selectedCourse && (
                          <span className={`text-[10px] font-extrabold px-2.5 py-0.5 rounded-md flex items-center gap-1 ${
                            scheduleStatus.canStart
                              ? 'bg-emerald-500/10 text-emerald-600 dark:bg-emerald-400/20 dark:text-emerald-300 border border-emerald-500/20'
                              : 'bg-amber-500/10 text-amber-600 dark:bg-amber-400/20 dark:text-amber-300 border border-amber-500/20'
                          }`}>
                            {scheduleStatus.canStart ? '🟢 Ready to Launch' : '🔒 Locked'}
                          </span>
                        )}
                      </div>

                      {!selectedCourse ? (
                        <div className="py-2 text-[11px] text-slate-400 dark:text-slate-500 text-center font-medium italic">
                          No subject course selected. Select a course above to view scheduled class time.
                        </div>
                      ) : (
                        <div className="space-y-1">
                          <div className="text-xs font-bold text-slate-800 dark:text-slate-100 flex items-center gap-1.5">
                            <Calendar className="w-3.5 h-3.5 text-slate-400 shrink-0" />
                            <span className="truncate">{scheduleStatus.displayText}</span>
                          </div>
                          <div className="text-[11px] font-medium text-slate-500 dark:text-slate-400">
                            {scheduleStatus.subText}
                          </div>

                          {!scheduleStatus.canStart && scheduleStatus.remaining !== '' && (
                            <div className="pt-2 mt-2 border-t border-slate-200/60 dark:border-slate-700/60 flex items-center justify-between text-[11px]">
                              <span className="text-amber-600 dark:text-amber-400 font-semibold flex items-center gap-1 truncate w-full">
                                <Clock className="w-3.5 h-3.5 shrink-0 text-amber-500" />
                                {scheduleStatus.remaining ?? (() => {
                                  const { schedule_day, schedule_start } = selectedCourse;
                                  if (!schedule_start) return 'Flexible schedule';

                                  const daysOfWeek = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
                                  const campusClock = getCampusClock(scheduleNow);
                                  const currentDayName = campusClock.day;
                                  const currentDayIndex = daysOfWeek.indexOf(currentDayName);
                                  const startMinutes = parseScheduleTimeToMinutes(schedule_start);
                                  const currentMinutes = campusClock.minutes;

                                  const formattedDay = schedule_day ? (schedule_day.charAt(0).toUpperCase() + schedule_day.slice(1).toLowerCase()) : 'Today';
                                  const isSameDay = !schedule_day || formattedDay.toLowerCase() === currentDayName.toLowerCase();

                                  if (isSameDay && startMinutes !== null) {
                                    const diffMinutes = startMinutes - currentMinutes;
                                    if (diffMinutes > 0) {
                                      const hours = Math.floor(diffMinutes / 60);
                                      const mins = diffMinutes % 60;
                                      if (hours > 0) {
                                        return `Time Remaining: Starts in ${hours}h ${mins}m`;
                                      }
                                      return `Time Remaining: Starts in ${mins} mins`;
                                    }
                                  }

                                  const targetDayIndex = daysOfWeek.findIndex(d => d.toLowerCase() === formattedDay.toLowerCase());
                                  if (targetDayIndex !== -1) {
                                    let daysDiff = targetDayIndex - currentDayIndex;
                                    if (daysDiff <= 0) daysDiff += 7;
                                    return `Time Remaining: Starts in ${daysDiff} day${daysDiff > 1 ? 's' : ''} (${formattedDay} ${schedule_start})`;
                                  }

                                  return `Time Remaining: Scheduled for ${formattedDay} at ${schedule_start}`;
                                })()}
                              </span>
                            </div>
                          )}
                        </div>
                      )}
                    </div>
                  );
                })()}

                {/* Class Allocation Group */}
                <div className="space-y-1.5 relative" ref={groupDropdownRef}>
                  <label className="text-[10px] font-bold text-slate-400 dark:text-slate-400 uppercase tracking-wider">Class Allocation Group</label>
                  <div className="relative">
                    <button
                      key={`group-btn-${renderKey}-${classGroup}`}
                      type="button"
                      disabled={!selectedCourseId || groupsForCourse(selectedCourseId).length === 0}
                      onClick={() => {
                        if (!selectedCourseId || groupsForCourse(selectedCourseId).length === 0) return;
                        setIsGroupOpen(prev => !prev);
                        setIsCourseOpen(false);
                      }}
                      className={`w-full py-2.5 px-4 text-left flex items-center justify-between bg-slate-50 dark:bg-slate-800/90 border rounded-xl text-xs font-semibold text-slate-800 dark:text-slate-100 hover:bg-slate-100/70 dark:hover:bg-slate-700/80 transition-all cursor-pointer ${
                        !selectedCourseId ? 'opacity-60 cursor-not-allowed' : ''
                      } ${
                        isGroupOpen ? 'border-brand-blue dark:border-sky-400 ring-2 ring-brand-blue/20 dark:ring-sky-400/20' : 'border-slate-200 dark:border-slate-700'
                      }`}
                    >
                      <span className="truncate">
                        {!selectedCourseId
                          ? '-- Select Subject Course First --'
                          : groupsForCourse(selectedCourseId).length === 0
                            ? 'No classes of yours in this course today'
                          : !classGroup
                            ? '-- Select Class Allocation Group --'
                            : classGroup === 'All'
                              ? 'Lecture (All Allocation Groups)'
                              : `Group ${classGroup.replace('G', '')}`}
                      </span>
                      <ChevronDown className={`h-4 w-4 text-slate-400 dark:text-slate-400 shrink-0 ml-2 transition-transform duration-200 ${isGroupOpen ? 'rotate-180 text-brand-blue dark:text-sky-400' : ''}`} />
                    </button>

                    {isGroupOpen && selectedCourseId && (
                      <FloatingPanel className="absolute left-0 right-0 mt-1.5 max-h-60 overflow-y-auto bg-white/95 dark:bg-slate-900/95 backdrop-blur-xl border border-slate-200/80 dark:border-slate-700/80 shadow-2xl rounded-2xl p-1.5 z-50 animate-in fade-in zoom-in-95 duration-150">
                        {groupsForCourse(selectedCourseId).map((g) => {
                          const isSelected = classGroup === g;
                          const labelText = g === 'All' ? 'Lecture (All Allocation Groups)' : `Group ${g.replace('G', '')}`;
                          return (
                            <button
                              key={g}
                              type="button"
                              onClick={() => {
                                setClassGroup(g);
                                setIsGroupOpen(false);
                                triggerReRender();
                              }}
                              className={`group w-full text-left px-3.5 py-2.5 rounded-xl text-xs transition-all flex items-center justify-between cursor-pointer my-0.5 ${
                                isSelected 
                                  ? 'bg-brand-blue-light dark:bg-sky-500/20 text-brand-blue dark:text-sky-300 font-bold border border-brand-blue/20 dark:border-sky-500/30' 
                                  : 'text-slate-700 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800/80'
                              }`}
                            >
                              <span className="font-semibold text-slate-800 dark:text-slate-100 group-hover:text-brand-blue dark:group-hover:text-sky-300 transition-colors">
                                {labelText}
                              </span>
                              {isSelected && (
                                <span className="flex items-center gap-1 text-[10px] bg-brand-blue dark:bg-sky-500 text-white dark:text-slate-900 px-2 py-0.5 rounded-md font-extrabold shadow-xs shrink-0">
                                  <Check className="w-3 h-3 stroke-[3]" />
                                  Selected
                                </span>
                              )}
                            </button>
                          );
                        })}
                      </FloatingPanel>
                    )}
                  </div>
                </div>

                {/* Submit button with 1-hour window lock enforce */}
                {(() => {
                  const selectedCourse = selectedCourseId ? courses.find(c => {
                    const cId = getCourseIdentifier(c);
                    return cId && (
                      cId === selectedCourseId || 
                      String(c.id) === String(selectedCourseId) || 
                      (c.course_id && String(c.course_id) === String(selectedCourseId)) ||
                      c.course_code === selectedCourseId
                    );
                  }) : undefined;

                  const canStart = !!selectedCourse && checkScheduleStatus(selectedCourse).canStart;

                  const isLocked = !!selectedCourseId && !!classGroup && !canStart;
                  const isButtonDisabled = creating || !canStart || !selectedCourseId || !classGroup;

                  return (
                    <div className="relative group w-full mt-2">
                      <button
                        type="submit"
                        disabled={isButtonDisabled}
                        title={isLocked ? 'Opens 1h before class' : undefined}
                        className={`w-full uipro-button uipro-button-primary cursor-pointer transition-all ${
                          isButtonDisabled ? 'opacity-60 cursor-not-allowed bg-slate-400 hover:bg-slate-400' : ''
                        }`}
                      >
                        {creating
                          ? 'Launching...'
                          : !selectedCourseId
                            ? 'Select Subject Course'
                            : !classGroup
                              ? 'Select Class Allocation Group'
                              : !canStart
                                ? 'Locked'
                                : 'Start Active Session'}
                      </button>

                      {/* Floating tooltip on hover when locked */}
                      {isLocked && (
                        <div className="absolute left-1/2 -top-10 -translate-x-1/2 hidden group-hover:flex items-center gap-1.5 px-3 py-1.5 bg-slate-900/95 dark:bg-slate-100/95 text-white dark:text-slate-900 text-[11px] font-bold rounded-lg shadow-xl whitespace-nowrap z-50 pointer-events-none animate-in fade-in zoom-in-95 duration-150">
                          <span>Opens 1h before class</span>
                          <div className="absolute left-1/2 -bottom-1 -translate-x-1/2 border-4 border-transparent border-t-slate-900/95 dark:border-t-slate-100/95" />
                        </div>
                      )}
                    </div>
                  );
                })()}
              </form>
            </div>
          </div>
        </div>

        {/* Right Side: class overview, announcements (Span 1) */}
        <div className="space-y-6">
          
          {/* Compact read-only class overview */}
          <div className="uipro-card min-w-0 bg-white p-5">
            <div className="mb-3 flex items-center justify-between border-b border-slate-200 pb-3">
              <h4 className="flex items-center gap-1.5 text-[11px] font-extrabold uppercase tracking-wider text-slate-600">
                <Layers className="h-4 w-4 text-brand-blue" />
                Class Overview
              </h4>
              <button
                onClick={refreshClassOverview}
                className="flex h-8 w-8 cursor-pointer items-center justify-center rounded-lg border border-transparent text-slate-400 transition-colors hover:border-slate-200 hover:bg-slate-50 hover:text-brand-blue"
                title="Refresh class overview"
              >
                <RefreshCw className="h-3.5 w-3.5" />
              </button>
            </div>

            <div className="mb-3 grid grid-cols-3 gap-2">
              <div className="flex h-14 flex-col items-center justify-center rounded-xl border border-slate-200 bg-slate-50/80 text-center">
                {overviewLoading ? (
                  <div className="h-4 w-6 rounded shimmer-placeholder" />
                ) : (
                  <div className="text-sm font-extrabold text-slate-800">{activeSessions.length}</div>
                )}
                <div className="flex items-center gap-1 text-[8px] font-bold uppercase tracking-wide text-slate-500">
                  <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" /> Live
                </div>
              </div>
              <div className="flex h-14 flex-col items-center justify-center rounded-xl border border-slate-200 bg-slate-50/80 text-center">
                {overviewLoading ? (
                  <div className="h-4 w-6 rounded shimmer-placeholder" />
                ) : (
                  <div className="text-sm font-extrabold text-slate-800">{todayClasses.length}</div>
                )}
                <div className="flex items-center gap-1 text-[8px] font-bold uppercase tracking-wide text-slate-500">
                  <span className="h-1.5 w-1.5 rounded-full bg-brand-blue" /> Today
                </div>
              </div>
              <div className="flex h-14 flex-col items-center justify-center rounded-xl border border-slate-200 bg-slate-50/80 text-center">
                {overviewLoading ? (
                  <div className="h-4 w-6 rounded shimmer-placeholder" />
                ) : (
                  <div className="text-sm font-extrabold text-slate-800">{classesNeedingAttention.length}</div>
                )}
                <div className="flex items-center gap-1 text-[8px] font-bold uppercase tracking-wide text-slate-500">
                  <span className="h-1.5 w-1.5 rounded-full bg-amber-500" /> Review
                </div>
              </div>
            </div>

            <div className="max-h-[220px] space-y-2 overflow-y-auto pr-1">
              {overviewLoading ? (
                Array.from({ length: 3 }).map((_, i) => (
                  <div key={`overview-skeleton-${i}`} className="flex min-h-[68px] items-center justify-between gap-3 rounded-xl border border-slate-200 bg-white p-3">
                    <div className="min-w-0 flex-1 space-y-2">
                      <div className="flex items-center gap-1.5">
                        <div className="h-2.5 w-14 rounded shimmer-placeholder" />
                        <div className="h-3.5 w-16 rounded-md shimmer-placeholder" />
                      </div>
                      <div className="h-3 w-3/4 rounded shimmer-placeholder" />
                      <div className="h-2 w-1/3 rounded shimmer-placeholder" />
                    </div>
                    <div className="h-8 min-w-[54px] shrink-0 rounded-lg shimmer-placeholder" />
                  </div>
                ))
              ) : (
                <>
              {activeSessions.map(session => (
                <div key={`active-${session.id}`} className="flex min-h-[68px] items-center justify-between gap-3 rounded-xl border border-slate-200 bg-white p-3 transition-colors hover:border-brand-blue/25 hover:bg-slate-50/60">
                  <div className="min-w-0">
                    <div className="flex items-center gap-1.5">
                      <span className="font-mono text-[9px] font-extrabold text-brand-blue">{session.course_code}</span>
                      <span className="rounded-md bg-emerald-50 px-2 py-0.5 text-[8px] font-extrabold uppercase text-emerald-700">Live</span>
                    </div>
                    <p className="mt-1 truncate text-[11px] font-extrabold text-slate-800">{session.course_name}</p>
                    <p className="mt-0.5 text-[9px] font-semibold text-slate-500">{session.class_group}</p>
                  </div>
                  <button onClick={() => handleStartMonitor(session.id)} className="inline-flex h-8 min-w-[54px] shrink-0 items-center justify-center rounded-lg border border-brand-blue/20 bg-brand-blue-light/30 px-3 text-[9px] font-extrabold text-brand-blue transition-colors hover:border-brand-blue/35 hover:bg-brand-blue-light/60">
                    View
                  </button>
                </div>
              ))}

              {todayClasses
                .filter(lesson => !activeSessions.some(session => String(session.id) === String(lesson.id)))
                .map(lesson => {
                  const start = lesson.scheduled_start ? new Date(lesson.scheduled_start) : null;
                  const end = lesson.scheduled_end ? new Date(lesson.scheduled_end) : null;
                  return (
                    <div key={`today-${lesson.id}`} className="flex min-h-[68px] items-center justify-between gap-3 rounded-xl border border-slate-200 bg-white p-3 transition-colors hover:border-brand-blue/25 hover:bg-slate-50/60">
                      <div className="min-w-0">
                        <div className="flex items-center gap-1.5">
                          <span className="font-mono text-[9px] font-extrabold text-brand-blue">{lesson.course_code}</span>
                          <span className="rounded-md bg-blue-50 px-2 py-0.5 text-[8px] font-extrabold uppercase text-blue-600">{lesson.status?.replace('_', ' ')}</span>
                        </div>
                        <p className="mt-1 truncate text-[11px] font-extrabold text-slate-800">{lesson.course_name}</p>
                        <p className="mt-0.5 text-[9px] font-semibold text-slate-500">
                          {classTypeName(lesson)}{lesson.class_group !== 'All' ? ` ${lesson.class_group}` : ''} · {start?.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}–{end?.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })} · {lesson.room || 'Room TBA'}
                        </p>
                        {lesson.cancel_reason && <p className="mt-0.5 truncate text-[9px] font-semibold text-rose-600">{lesson.cancel_reason}</p>}
                      </div>
                      {classActions(lesson)}
                    </div>
                  );
                })}

              {classesNeedingAttention
                .filter(lesson => !todayClasses.some(today => String(today.id) === String(lesson.id)))
                .map(lesson => {
                  const start = lesson.scheduled_start ? new Date(lesson.scheduled_start) : null;
                  return (
                    <div key={`review-${lesson.id}`} className="flex min-h-[68px] items-center justify-between gap-3 rounded-xl border border-slate-200 bg-white p-3 transition-colors hover:border-brand-blue/25 hover:bg-slate-50/60">
                      <div className="flex min-w-0 items-center gap-2.5">
                        <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-amber-50">
                          <AlertTriangle className="h-4 w-4 text-amber-600" />
                        </div>
                        <div className="min-w-0">
                          <div className="flex items-center gap-1.5">
                            <span className="font-mono text-[9px] font-extrabold text-brand-blue">{lesson.course_code}</span>
                            <span className="rounded-md bg-amber-50 px-2 py-0.5 text-[8px] font-extrabold uppercase text-amber-700">Needs review</span>
                          </div>
                          <p className="mt-1 truncate text-[11px] font-extrabold text-slate-800">{classTypeName(lesson)}{lesson.class_group !== 'All' ? ` ${lesson.class_group}` : ''}</p>
                          <p className="mt-0.5 text-[9px] font-semibold text-slate-500">
                            {start?.toLocaleDateString([], { day: 'numeric', month: 'short' })} {start?.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })} · {lesson.room || 'Room TBA'}
                          </p>
                        </div>
                      </div>
                      {classActions(lesson)}
                    </div>
                  );
                })}

              {activeSessions.length === 0 && todayClasses.length === 0 && classesNeedingAttention.length === 0 && (
                <div className="py-6 text-center text-xs font-semibold text-slate-400">No class updates</div>
              )}
                </>
              )}
            </div>
          </div>

          {/* Announcements Card */}
          <div className="uipro-card bg-white p-5 min-w-0 overflow-hidden">
            <div className="pb-3 border-b border-slate-200 mb-3">
              <h4 className="text-[11px] font-extrabold text-slate-600 uppercase tracking-wider flex items-center gap-1.5">
                <Bell className="h-4 w-4 text-brand-blue" />
                Latest Notices
              </h4>
            </div>

            <div className="space-y-3">
              {announcements.map((notice) => (
                <div key={notice.id} data-notice-record={String(notice.id)} className="group relative min-w-0 overflow-hidden p-3.5 bg-slate-50 border border-slate-200 rounded-xl space-y-1.5 transition-all hover:-translate-y-px hover:border-blue-300 hover:bg-white hover:shadow-md">
                  <CardOpenButton label={`Open notice: ${notice.title}`} onOpen={button => noticeView.show(notice.source, button)} />
                  <div className="flex items-center justify-between gap-3 min-w-0">
                    <span className="text-[11px] font-bold text-blue-700 bg-blue-100 px-2 py-0.5 rounded-full truncate">
                      {notice.type}
                    </span>
                    <span className="text-xs font-semibold text-slate-500 shrink-0">{notice.date}</span>
                  </div>
                  {notice.important && <span className="inline-flex items-center gap-1 rounded-full bg-rose-50 px-2 py-0.5 text-[11px] font-bold text-rose-700"><Flag className="h-3 w-3" />High priority</span>}
                  <h5 className="text-sm font-extrabold text-slate-900 leading-snug break-words">{notice.title}</h5>
                  <p className="line-clamp-3 text-xs font-medium text-slate-600 leading-relaxed whitespace-pre-wrap break-words [overflow-wrap:anywhere]">
                    {notice.body}
                  </p>
                  <div className="flex items-center justify-between gap-3 pt-1 text-xs">
                    <span className="text-slate-500">{notice.ago ? `Posted ${notice.ago}` : ''}</span>
                    <span className="inline-flex items-center gap-1 font-semibold text-brand-blue transition-transform group-hover:translate-x-0.5">View details<ChevronRight className="h-4 w-4" /></span>
                  </div>
                </div>
              ))}
            </div>
          </div>

        </div>

      </div>

      <AnnouncementDetailsDialog notice={noticeView.record} gone={noticeView.gone} viewer="staff" onClose={noticeView.close}
        loadAttachment={(notice, signal) => apiService.lecturerDownloadAnnouncementAttachment(notice.id, signal)} />

    </div>
  );
};
