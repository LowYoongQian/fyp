import { FloatingPanel } from '../../components/FloatingPanel';
import { TextInput } from '../../components/LimitedTextField';
import React, { useState, useEffect, useRef } from 'react';
import { apiService, clearApiCache } from '../../services/api';
import type { Course, ActiveSession } from '../../services/api';
import { Search, Calendar, ChevronDown, Check, AlertTriangle, X, ChevronLeft, ChevronRight } from 'lucide-react';
import { swalError } from '../../utils/swal';
import { apiErrorMessage } from '../../utils/apiError';

interface DailyAttendanceRecord {
  studentId: number | string;
  studentName: string;
  studentCode: string;
  studentEmail: string;
  classGroup: string;
  status: 'pending' | 'present' | 'absent' | 'leave';
  markedAt?: string;
  deviceIp?: string;
}

const normalizeClassGroup = (group?: string | null) => {
  const normalized = String(group || '').trim().replace(/\s+/g, '').toUpperCase();
  return normalized.startsWith('GROUP') ? `G${normalized.slice(5)}` : normalized;
};

/** When a class takes place: its scheduled start; an older class without one falls back to when it was opened. */
const classTime = (session: ActiveSession) => session.scheduled_start || session.opened_at || '';
const CLASS_TYPES: Record<string, string> = { Lecture: 'Lecture', Tutor: 'Tutorial', Practical: 'Practical' };
/** The class's own type from the server; a replacement says so. Nothing is invented when the type is not recorded. */
const classTypeLabel = (session: ActiveSession) => {
  const type = session.role ? (CLASS_TYPES[session.role] || session.role) : 'Type not recorded';
  return session.replacement_for_session_id ? `Replacement · ${type}` : type;
};
const groupLabel = (group?: string | null) => normalizeClassGroup(group) === 'ALL' ? 'All groups' : `Group ${String(group || '').replace(/^G/i, '')}`;
const clockTime = (iso?: string | null) => iso ? new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '';
/** The class's own scheduled time ("10:00 AM – 12:00 PM"), or when it was opened for an older class without one. */
const classTimeRange = (session: ActiveSession) => session.scheduled_start && session.scheduled_end
  ? `${clockTime(session.scheduled_start)} – ${clockTime(session.scheduled_end)}`
  : session.opened_at ? `Opened ${clockTime(session.opened_at)}` : 'Time not recorded';
const classStatus = (session: ActiveSession) => session.is_open || session.status === 'open' ? 'Open' : session.status === 'completed' ? 'Completed' : (session.status || 'Closed');

export const Attendance: React.FC = () => {
  const [courses, setCourses] = useState<Course[]>([]);
  const [students, setStudents] = useState<any[]>([]);
  
  const [selectedCourseId, setSelectedCourseId] = useState<string>('');
  const [isCourseDropdownOpen, setIsCourseDropdownOpen] = useState(false);
  const [selectedGroup, setSelectedGroup] = useState<string>('');
  const [searchQuery, setSearchQuery] = useState('');
  
  // Real Class Sessions State
  const [sessions, setSessions] = useState<ActiveSession[]>([]);
  const [selectedSessionId, setSelectedSessionId] = useState<string>('');
  const [selectedDate, setSelectedDate] = useState<string>('');
  const [isCalendarOpen, setIsCalendarOpen] = useState(false);
  const [calendarMonth, setCalendarMonth] = useState<Date>(new Date());
  const [isSessionDropdownOpen, setIsSessionDropdownOpen] = useState(false);
  const [isGroupDropdownOpen, setIsGroupDropdownOpen] = useState(false);
  const [loadingSessions, setLoadingSessions] = useState(false);
  
  // Attendance records state
  const [records, setRecords] = useState<DailyAttendanceRecord[]>([]);
  const [copiedStudentId, setCopiedStudentId] = useState<number | string | null>(null);
  const attendanceMutationVersions = useRef(new Map<string, number>());

  // Load initial courses, students, and enrolments
  useEffect(() => {
    const loadInitialData = async () => {
      try {
        const [coursesList, studentsList] = await Promise.all([
          apiService.getCourses(),
          apiService.getStudents(),
        ]);
        setCourses(coursesList);
        setStudents(studentsList);
      } catch (err) {
        console.error("Failed to load initial data in Attendance:", err);
      }
    };
    loadInitialData();
  }, []);

  // Fetch real class sessions from backend when course changes
  useEffect(() => {
    const loadSessions = async () => {
      if (!selectedCourseId) {
        setSessions([]);
        setSelectedSessionId('');
        return;
      }
      // No class, group or roster of the previous course may show while this one loads.
      setSessions([]);
      setSelectedSessionId('');
      setRecords([]);
      setLoadingSessions(true);
      try {
        const data = await apiService.getCourseSessions(selectedCourseId);
        setSessions(data);
      } catch (err) {
        console.error("Failed to load sessions:", err);
        setSessions([]);
        // The course left the current semester while this page was open: refresh the list so it is not offered again.
        if ((err as { response?: { status?: number } })?.response?.status === 403) {
          clearApiCache();
          setSelectedCourseId('');
          apiService.getCourses().then(setCourses).catch(() => undefined);
        }
      } finally {
        setLoadingSessions(false);
      }
    };
    loadSessions();
  }, [selectedCourseId]);

  const getLocalDateString = (isoStr?: string) => {
    if (!isoStr) return '';
    try {
      const date = new Date(isoStr);
      if (isNaN(date.getTime())) return '';
      const yyyy = date.getFullYear();
      const mm = String(date.getMonth() + 1).padStart(2, '0');
      const dd = String(date.getDate()).padStart(2, '0');
      return `${yyyy}-${mm}-${dd}`;
    } catch (e) {
      return '';
    }
  };

  const monthNames = [
    "January", "February", "March", "April", "May", "June", 
    "July", "August", "September", "October", "November", "December"
  ];

  const getFormattedDateStr = (year: number, monthIndex: number, day: number) => {
    const tempDate = new Date(year, monthIndex, day);
    const yyyy = tempDate.getFullYear();
    const mm = String(tempDate.getMonth() + 1).padStart(2, '0');
    const dd = String(tempDate.getDate()).padStart(2, '0');
    return `${yyyy}-${mm}-${dd}`;
  };

  const renderCalendar = () => {
    const year = calendarMonth.getFullYear();
    const month = calendarMonth.getMonth();
    const firstDayIndex = new Date(year, month, 1).getDay();
    const totalDays = new Date(year, month + 1, 0).getDate();
    const prevTotalDays = new Date(year, month, 0).getDate();
    
    const days = [];
    
    // Previous month's days offset
    for (let i = firstDayIndex - 1; i >= 0; i--) {
      days.push({
        day: prevTotalDays - i,
        isCurrentMonth: false,
        dateStr: getFormattedDateStr(year, month - 1, prevTotalDays - i)
      });
    }
    
    // Current month's days
    for (let i = 1; i <= totalDays; i++) {
      days.push({
        day: i,
        isCurrentMonth: true,
        dateStr: getFormattedDateStr(year, month, i)
      });
    }
    
    // Next month's days leading to 42 cells grid
    const gridTotal = 42;
    const nextDaysCount = gridTotal - days.length;
    for (let i = 1; i <= nextDaysCount; i++) {
      days.push({
        day: i,
        isCurrentMonth: false,
        dateStr: getFormattedDateStr(year, month + 1, i)
      });
    }
    
    return days;
  };

  const handlePrevMonth = (e: React.MouseEvent) => {
    e.stopPropagation();
    setCalendarMonth(prev => new Date(prev.getFullYear(), prev.getMonth() - 1, 1));
  };

  const handleNextMonth = (e: React.MouseEvent) => {
    e.stopPropagation();
    setCalendarMonth(prev => new Date(prev.getFullYear(), prev.getMonth() + 1, 1));
  };

  const handleSelectDay = (dateStr: string) => {
    if (!availableSessionDates.has(dateStr)) return;
    const normalizedGroup = normalizeClassGroup(selectedGroup);
    const matchingSession = sessions.find((session) => (
      normalizeClassGroup(session.class_group) === normalizedGroup
      && getLocalDateString(classTime(session)) === dateStr
    ));
    setSelectedDate(dateStr);
    setSelectedSessionId(matchingSession ? String(matchingSession.id) : '');
    setRecords([]);
    setIsCalendarOpen(false);
  };

  // The group options are the groups of this person's own classes in the course (the server lists only classes they are
  // responsible for), Lecture ("All") first; the first is chosen by default. No group is offered that has no class of theirs.
  const groupOptions = React.useMemo(() => {
    const byKey = new Map<string, string>();
    sessions.forEach(session => {
      const key = normalizeClassGroup(session.class_group);
      if (key && !byKey.has(key)) byKey.set(key, session.class_group);
    });
    const order = (key: string) => key === 'ALL' ? -1 : parseInt(key.replace(/^G/, ''), 10) || 0;
    return Array.from(byKey.entries()).sort(([a], [b]) => order(a) - order(b)).map(([, group]) => group);
  }, [sessions]);

  useEffect(() => {
    if (loadingSessions) return;
    if (!groupOptions.some(group => normalizeClassGroup(group) === normalizeClassGroup(selectedGroup))) {
      setSelectedGroup(groupOptions[0] || '');
      setSelectedDate('');
    }
  }, [groupOptions, loadingSessions, selectedGroup]);

  // Filter sessions by selectedGroup and selectedDate, and auto-select most recent
  const groupSessions = React.useMemo(() => {
    const normalizedGroup = normalizeClassGroup(selectedGroup);
    let filtered = sessions.filter(s => normalizeClassGroup(s.class_group) === normalizedGroup);
    if (selectedDate) {
      filtered = filtered.filter(s => {
        const localDate = getLocalDateString(classTime(s));
        return localDate === selectedDate;
      });
    }
    return filtered;
  }, [sessions, selectedGroup, selectedDate]);

  useEffect(() => {
    if (groupSessions.length > 0) {
      // Auto select the first (most recent) session
      setSelectedSessionId(groupSessions[0].id.toString());
    } else {
      setSelectedSessionId('');
    }
  }, [groupSessions]);

  // Load attendance records when selected session changes
  useEffect(() => {
    if (!selectedSessionId) {
      setRecords([]);
      return;
    }

    let cancelled = false;
    setRecords([]);
    
    const loadAttendance = async () => {
      try {
        const data = await apiService.getSessionAttendance(selectedSessionId);
        
        // Map student records
        const mapped = data.attendance_list.map(s => {
          const studentDetail = students.find(stud => stud.id === s.student_id);
          const email = studentDetail ? studentDetail.email : '';
          
          let finalStatus: DailyAttendanceRecord['status'] = 'pending';
          if (s.status === 'present') {
            finalStatus = 'present';
          } else if (s.status === 'leave') {
            finalStatus = 'leave';
          } else if (s.status === 'absent') {
            finalStatus = data.is_open ? 'pending' : 'absent';
          } else {
            finalStatus = data.is_open ? 'pending' : 'absent';
          }
          
          return {
            studentId: s.student_id,
            studentName: s.student_name,
            studentCode: s.student_code,
            studentEmail: email,
            classGroup: data.class_group,
            status: finalStatus,
            markedAt: s.marked_at || undefined,
            deviceIp: s.source_ip || undefined,
          };
        });
        
        if (!cancelled) setRecords(mapped);
      } catch (err) {
        console.error("Failed to load session attendance:", err);
        if (!cancelled) setRecords([]);
      }
    };
    
    loadAttendance();
    return () => {
      cancelled = true;
    };
  }, [selectedSessionId, students]);

  const handleMarkPresent = async (studentId: number | string) => {
    if (!selectedSessionId) return;
    const previousRecord = records.find(record => String(record.studentId) === String(studentId));
    if (!previousRecord) return;
    const mutationKey = String(studentId);
    const mutationVersion = (attendanceMutationVersions.current.get(mutationKey) || 0) + 1;
    attendanceMutationVersions.current.set(mutationKey, mutationVersion);

    setRecords(prev => prev.map(record => String(record.studentId) === mutationKey
      ? {
          ...record,
          status: 'present' as const,
          markedAt: new Date().toISOString(),
          deviceIp: 'Staff Override',
        }
      : record
    ));

    try {
      await apiService.updateLecturerAttendance(selectedSessionId, studentId, 'present');
    } catch (err) {
      console.error("Failed to override attendance present:", err);
      if (attendanceMutationVersions.current.get(mutationKey) === mutationVersion) {
        setRecords(prev => prev.map(record => String(record.studentId) === mutationKey ? previousRecord : record));
        swalError('Save failed', `${apiErrorMessage(err, 'The change could not be saved.')} Attendance was restored.`);
      }
    } finally {
      if (attendanceMutationVersions.current.get(mutationKey) === mutationVersion) {
        attendanceMutationVersions.current.delete(mutationKey);
      }
    }
  };

  const handleMarkAbsent = async (studentId: number | string) => {
    if (!selectedSessionId) return;
    const previousRecord = records.find(record => String(record.studentId) === String(studentId));
    if (!previousRecord) return;
    const mutationKey = String(studentId);
    const mutationVersion = (attendanceMutationVersions.current.get(mutationKey) || 0) + 1;
    attendanceMutationVersions.current.set(mutationKey, mutationVersion);
    const currentSession = sessions.find(s => s.id.toString() === selectedSessionId);
    const isOpen = currentSession ? currentSession.is_open : false;

    setRecords(prev => prev.map(record => String(record.studentId) === mutationKey
      ? {
          ...record,
          status: isOpen ? ('pending' as const) : ('absent' as const),
          markedAt: undefined,
          deviceIp: undefined,
        }
      : record
    ));

    try {
      await apiService.updateLecturerAttendance(selectedSessionId, studentId, 'absent');
    } catch (err) {
      console.error("Failed to override attendance absent:", err);
      if (attendanceMutationVersions.current.get(mutationKey) === mutationVersion) {
        setRecords(prev => prev.map(record => String(record.studentId) === mutationKey ? previousRecord : record));
        swalError('Save failed', `${apiErrorMessage(err, 'The change could not be saved.')} Attendance was restored.`);
      }
    } finally {
      if (attendanceMutationVersions.current.get(mutationKey) === mutationVersion) {
        attendanceMutationVersions.current.delete(mutationKey);
      }
    }
  };

  const handleSelectAllToggle = () => {
    if (!selectedSessionId) return;
    const allPresent = filteredRecords.length > 0 && filteredRecords.every(r => r.status === 'present');
    filteredRecords.forEach(record => {
      void (allPresent ? handleMarkAbsent(record.studentId) : handleMarkPresent(record.studentId));
    });
  };

  const handleCopyEmail = (email: string, studentId: number | string) => {
    if (!email) return;
    navigator.clipboard.writeText(email);
    setCopiedStudentId(studentId);
    setTimeout(() => {
      setCopiedStudentId(null);
    }, 2000);
  };

  const formatDateTime = (dateStr?: string) => {
    if (!dateStr) return '—';
    try {
      const date = new Date(dateStr);
      if (isNaN(date.getTime())) {
        return dateStr;
      }
      const yyyy = date.getFullYear();
      const mm = String(date.getMonth() + 1).padStart(2, '0');
      const dd = String(date.getDate()).padStart(2, '0');
      const hh = String(date.getHours()).padStart(2, '0');
      const min = String(date.getMinutes()).padStart(2, '0');
      const ss = String(date.getSeconds()).padStart(2, '0');
      return `${yyyy}-${mm}-${dd} ${hh}:${min}:${ss}`;
    } catch (e) {
      return dateStr;
    }
  };

  // Filter list by search query
  const filteredRecords = records.filter(r => 
    r.studentName.toLowerCase().includes(searchQuery.toLowerCase()) ||
    r.studentCode.toLowerCase().includes(searchQuery.toLowerCase())
  );

  const stats = React.useMemo(() => records.reduce(
    (summary, record) => {
      summary.total += 1;
      if (record.status === 'present') summary.present += 1;
      if (record.status === 'absent') summary.absent += 1;
      if (record.status === 'leave') summary.leave += 1;
      return summary;
    },
    { total: 0, present: 0, absent: 0, leave: 0 }
  ), [records]);

  const availableSessionDates = React.useMemo(() => {
    const dates = new Map<string, number>();

    sessions.forEach((session) => {
      const belongsToGroup = normalizeClassGroup(session.class_group) === normalizeClassGroup(selectedGroup);
      if (!belongsToGroup) return;

      const date = getLocalDateString(classTime(session));
      if (date) dates.set(date, (dates.get(date) || 0) + 1);
    });

    return dates;
  }, [sessions, selectedGroup]);

  const availableDateList = React.useMemo(
    () => Array.from(availableSessionDates.keys()).sort(),
    [availableSessionDates]
  );

  useEffect(() => {
    setSelectedDate((current) => (
      current && !availableSessionDates.has(current) ? '' : current
    ));

    const latestDate = availableDateList[availableDateList.length - 1];
    if (latestDate) {
      const [year, month] = latestDate.split('-').map(Number);
      setCalendarMonth(new Date(year, month - 1, 1));
    }
  }, [availableSessionDates, availableDateList]);

  const selectedCourseLabel = React.useMemo(() => {
    if (!selectedCourseId) return '---Select Subject Course---';
    const matchedCourse = courses.find(c =>
      String(c.id) === String(selectedCourseId) || c.course_code === selectedCourseId
    );
    return matchedCourse
      ? `${matchedCourse.course_code} - ${matchedCourse.course_name}`
      : selectedCourseId;
  }, [courses, selectedCourseId]);

  const selectedDateLabel = React.useMemo(() => {
    if (loadingSessions) return 'Loading session dates...';
    if (!selectedDate) return '---Select Session Date---';
    return new Date(`${selectedDate}T00:00:00`).toLocaleDateString('en-MY', {
      weekday: 'short',
      day: 'numeric',
      month: 'short',
      year: 'numeric',
    });
  }, [loadingSessions, selectedDate]);

  const selectedSession = React.useMemo(
    () => sessions.find(session => String(session.id) === String(selectedSessionId)),
    [sessions, selectedSessionId]
  );

  const selectedSessionLabel = React.useMemo(() => {
    if (loadingSessions) return 'Loading sessions...';
    if (!selectedSession) return sessions.length === 0 ? '--- No classes ---' : '--- No Session Found ---';
    const date = classTime(selectedSession) ? new Date(classTime(selectedSession)) : null;
    const dateLabel = date && !Number.isNaN(date.getTime())
      ? date.toLocaleDateString('en-MY', { day: 'numeric', month: 'short', year: 'numeric' })
      : 'Date not recorded';
    return `${dateLabel} · ${classTypeLabel(selectedSession)} · ${classTimeRange(selectedSession)} (${classStatus(selectedSession)})`;
  }, [loadingSessions, selectedSession]);

  return (
    <div className="space-y-6">
      {/* Header Banner */}
      <div className="uipro-card bg-white/75 relative overflow-hidden flex flex-col md:flex-row md:items-center justify-between gap-4">
        <div className="space-y-1">
          <h2 className="text-xl font-display font-bold text-slate-800 flex items-center gap-2">
            <Calendar className="h-5.5 w-5.5 text-brand-blue" />
            Daily Attendance Management
          </h2>
          <p className="text-xs text-slate-500">
            Review check-ins and correct attendance records.
          </p>
        </div>

        {/* Stats summary banner */}
        <div key={`attendance-stats-${stats.present}-${stats.absent}-${stats.leave}-${stats.total}`} className="flex flex-wrap items-center gap-4 bg-slate-50 border border-slate-200/60 rounded-xl px-4 py-2 text-xs font-semibold text-slate-650">
          <div className="flex items-center gap-1.5">
            <span className="w-2 h-2 rounded-full bg-success-green animate-pulse" />
            <span>Present: <strong className="text-slate-800">{stats.present}</strong></span>
          </div>
          <div className="w-[1px] h-4 bg-slate-200" />
          <div className="flex items-center gap-1.5">
            <span className="w-2 h-2 rounded-full bg-danger-red" />
            <span>Absent: <strong className="text-slate-800">{stats.absent}</strong></span>
          </div>
          <div className="w-[1px] h-4 bg-slate-200" />
          <span>On Leave: <strong className="text-slate-800">{stats.leave}</strong></span>
          <div className="w-[1px] h-4 bg-slate-200" />
          <span>Total: <strong className="text-slate-800">{stats.total}</strong></span>
        </div>
      </div>

      {/* Control Roster Section */}
      <div className="grid grid-cols-1 lg:grid-cols-4 gap-6 items-start">
        
        {/* Left Side: Filters Card */}
        <div className={`uipro-card bg-white p-5 space-y-4 relative ${isCourseDropdownOpen || isGroupDropdownOpen || isSessionDropdownOpen || isCalendarOpen ? 'z-50' : 'z-10'}`}>
          <h3 className="text-xs font-bold text-slate-700 uppercase tracking-wider pb-2 border-b border-slate-100">
            Class Roster Filters
          </h3>

          <div className="space-y-3 font-sans">
            {/* Course select */}
            <div className="space-y-1 relative">
              <label className="text-[10px] font-bold text-slate-400 uppercase tracking-wider">Subject Course</label>
              
              {isCourseDropdownOpen && (
                <div 
                  className="fixed inset-0 z-30" 
                  onClick={() => setIsCourseDropdownOpen(false)} 
                />
              )}
              
              <div className={`relative ${isCourseDropdownOpen ? 'z-50' : 'z-45'}`}>
                <button
                  key={`attendance-course-trigger-${selectedCourseId}`}
                  type="button"
                  onClick={() => {
                    setIsGroupDropdownOpen(false);
                    setIsCalendarOpen(false);
                    setIsSessionDropdownOpen(false);
                    setIsCourseDropdownOpen(!isCourseDropdownOpen);
                  }}
                  className="w-full py-2.5 text-left flex items-center justify-between bg-slate-50 border border-slate-200 rounded-xl px-4 text-xs font-semibold text-slate-700 hover:bg-slate-100/50 transition-all cursor-pointer"
                  title={selectedCourseLabel}
                >
                  <span key={`attendance-course-label-${selectedCourseId}`} className="truncate">
                    {selectedCourseLabel}
                  </span>
                  <ChevronDown className="h-4 w-4 text-slate-400 shrink-0 ml-2" />
                </button>
                
                {isCourseDropdownOpen && (
                  <FloatingPanel className="absolute left-0 right-0 mt-1.5 max-h-60 overflow-y-auto bg-white/95 backdrop-blur-md border border-slate-200 rounded-xl shadow-lg z-50 animate-in fade-in duration-100">
                    <button
                      type="button"
                      onClick={() => {
                        setSelectedCourseId('');
                        setSelectedGroup('');
                        setSelectedDate('');
                        setSelectedSessionId('');
                        setRecords([]);
                        setIsCourseDropdownOpen(false);
                      }}
                      className={`group w-full text-left px-4 py-2.5 text-xs text-slate-500 hover:bg-brand-blue hover:text-white transition-all flex flex-col gap-0.5 border-b border-slate-100 last:border-b-0 cursor-pointer ${
                        selectedCourseId === '' ? 'bg-slate-50 font-bold text-brand-blue' : ''
                      }`}
                    >
                      <span className="font-semibold group-hover:text-white/90">---Select Subject Course---</span>
                    </button>
                    {courses.length === 0 && (
                      <p className="px-4 py-3 text-xs text-slate-500">You have no courses in the current semester.</p>
                    )}
                    {courses.map((c) => {
                      const isSelected = String(selectedCourseId) === String(c.id) || selectedCourseId === c.course_code;
                      return (
                        <button
                          key={c.id}
                          type="button"
                          onClick={() => {
                            setSelectedCourseId(String(c.id));
                            setSelectedGroup('');
                            setSelectedDate('');
                            setSelectedSessionId('');
                            setRecords([]);
                            setIsCourseDropdownOpen(false);
                          }}
                          className={`group w-full text-left px-4 py-2.5 text-xs text-slate-700 hover:bg-brand-blue hover:text-white transition-all flex items-center justify-between border-b border-slate-100 last:border-b-0 cursor-pointer ${
                            isSelected ? 'bg-slate-50 font-bold' : ''
                          }`}
                        >
                          <div className="flex flex-col gap-0.5 min-w-0">
                            <span className="font-semibold font-mono text-brand-blue group-hover:text-white/90 transition-colors">{c.course_code}</span>
                            <span className="text-[10px] text-slate-500 group-hover:text-white/80 transition-colors truncate">{c.course_name}</span>
                          </div>
                          {isSelected && (
                            <span className="text-[10px] bg-brand-blue text-white group-hover:bg-white group-hover:text-brand-blue px-2 py-0.5 rounded-md font-extrabold transition-colors ml-2 shrink-0">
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

            {/* Group select */}
            <div className="space-y-1.5 relative">
              <label className="text-[10px] font-bold text-slate-400 uppercase tracking-wider">Class Group</label>
              <div className="relative">
                <button
                  key={`attendance-group-trigger-${selectedGroup}`}
                  type="button"
                  onClick={() => {
                    setIsCourseDropdownOpen(false);
                    setIsCalendarOpen(false);
                    setIsSessionDropdownOpen(false);
                    setIsGroupDropdownOpen(prev => !prev);
                  }}
                  className="w-full uipro-input py-2 px-3.5 text-left flex items-center justify-between bg-slate-50 border border-slate-200 rounded-xl text-xs text-slate-700 hover:bg-slate-100/50 transition-all cursor-pointer font-semibold"
                >
                  <span key={`attendance-group-label-${selectedGroup}`} className="truncate">
                    {!selectedCourseId ? 'Select a course first' : loadingSessions ? 'Loading classes...'
                      : !selectedGroup ? 'No classes in this course' : selectedGroup === 'All' ? 'Full Lecture Session' : `Group ${selectedGroup.replace('G', '')}`}
                  </span>
                  <ChevronDown className="h-4 w-4 text-slate-400 shrink-0 ml-2" />
                </button>

                {isGroupDropdownOpen && groupOptions.length > 0 && (
                  <>
                    <div className="fixed inset-0 z-30" onClick={() => setIsGroupDropdownOpen(false)} />
                    <FloatingPanel className="absolute left-0 right-0 mt-1 max-h-56 overflow-y-auto bg-white/95 backdrop-blur-md border border-slate-200 rounded-xl shadow-lg z-50 animate-in fade-in duration-100">
                    {groupOptions.map((g) => (
                      <button
                        key={g}
                        type="button"
                        onClick={() => {
                          setSelectedGroup(g);
                          setSelectedDate('');
                          setSelectedSessionId('');
                          setRecords([]);
                          setIsGroupDropdownOpen(false);
                        }}
                        className={`group w-full text-left px-3.5 py-2 text-xs text-slate-700 hover:bg-brand-blue hover:text-white transition-all flex items-center justify-between border-b border-slate-100 last:border-b-0 cursor-pointer ${
                          selectedGroup === g ? 'bg-slate-50 font-bold' : ''
                        }`}
                      >
                        <span className="font-semibold text-slate-800 group-hover:text-white transition-colors">
                          {g === 'All' ? 'Full Lecture Session' : `Group ${g.replace('G', '')}`}
                        </span>
                        {selectedGroup === g && (
                          <span className="text-[10px] bg-brand-blue text-white group-hover:bg-white group-hover:text-brand-blue px-2 py-0.5 rounded-md font-extrabold transition-colors">
                            Selected
                          </span>
                        )}
                      </button>
                    ))}
                    </FloatingPanel>
                  </>
                )}
              </div>
            </div>

            {/* Calendar Date Filter */}
            {selectedCourseId && (
              <div className="space-y-1 relative pt-2 border-t border-slate-100">
                <label className="text-[10px] font-bold text-slate-400 uppercase tracking-wider">Select Session Date</label>
                
                {isCalendarOpen && (
                  <div 
                    className="fixed inset-0 z-30" 
                    onClick={() => setIsCalendarOpen(false)} 
                  />
                )}

                <div className={`relative ${isCalendarOpen ? 'z-50' : 'z-45'}`}>
                  <button
                    key={`attendance-date-trigger-${selectedDate || 'empty'}`}
                    type="button"
                    onClick={() => {
                      setIsCourseDropdownOpen(false);
                      setIsGroupDropdownOpen(false);
                      setIsSessionDropdownOpen(false);
                      setIsCalendarOpen(!isCalendarOpen);
                    }}
                    disabled={loadingSessions}
                    className="w-full py-2.5 text-left flex items-center justify-between bg-slate-50 border border-slate-200 rounded-xl px-4 text-xs font-semibold text-slate-700 hover:bg-slate-100/50 transition-all cursor-pointer disabled:cursor-not-allowed disabled:text-slate-400 disabled:hover:bg-slate-50"
                    title={selectedDateLabel}
                  >
                    <span key={`attendance-date-label-${selectedDate || 'empty'}`} className="truncate flex items-center gap-2">
                      <Calendar className="h-3.5 w-3.5 text-slate-450 shrink-0" />
                      {selectedDateLabel}
                    </span>
                    <div className="flex items-center gap-1.5">
                      {selectedDate && (
                        <span
                          onClick={(e) => {
                            e.stopPropagation();
                            setSelectedDate('');
                          }}
                          className="p-0.5 rounded-md hover:bg-slate-200 text-slate-400 hover:text-rose-500 transition-all cursor-pointer"
                          title="Clear date"
                        >
                          <X className="h-3.5 w-3.5" />
                        </span>
                      )}
                      <ChevronDown className="h-4 w-4 text-slate-400 shrink-0" />
                    </div>
                  </button>

                  {isCalendarOpen && (
                    <FloatingPanel animateEntrance={false} className="absolute left-0 right-0 mt-1.5 p-3.5 bg-white/95 backdrop-blur-md border border-slate-200 rounded-xl shadow-xl z-50 animate-in fade-in duration-100 font-sans w-full min-w-[250px]">
                      {/* Calendar Header */}
                      <div className="flex items-center justify-between pb-2 mb-2 border-b border-slate-100">
                        <button
                          type="button"
                          onClick={handlePrevMonth}
                          className="p-1 rounded-lg hover:bg-slate-100 text-slate-500 hover:text-slate-800 transition-colors cursor-pointer"
                        >
                          <ChevronLeft className="h-4 w-4" />
                        </button>
                        <span className="text-xs font-bold text-slate-700">
                          {monthNames[calendarMonth.getMonth()]} {calendarMonth.getFullYear()}
                        </span>
                        <button
                          type="button"
                          onClick={handleNextMonth}
                          className="p-1 rounded-lg hover:bg-slate-100 text-slate-500 hover:text-slate-800 transition-colors cursor-pointer"
                        >
                          <ChevronRight className="h-4 w-4" />
                        </button>
                      </div>

                      <div className="mb-2 flex items-center justify-between rounded-lg bg-blue-50 px-2.5 py-1.5 text-[10px] font-semibold text-slate-500">
                        <span className="flex items-center gap-1.5">
                          <span className="h-2 w-2 rounded-full bg-brand-blue" />
                          Dates with sessions
                        </span>
                        <span className="font-bold text-brand-blue">{availableDateList.length} available</span>
                      </div>

                      {/* Weekdays */}
                      <div className="grid grid-cols-7 gap-1 text-center text-[10px] font-bold text-slate-400 uppercase tracking-wider mb-1">
                        {['Su', 'Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa'].map(d => (
                          <div key={d} className="py-0.5">{d}</div>
                        ))}
                      </div>

                      {/* Days Grid */}
                      <div className="grid grid-cols-7 gap-1">
                        {renderCalendar().map((cell, idx) => {
                          const isSelected = cell.dateStr === selectedDate;
                          const isToday = cell.dateStr === getFormattedDateStr(new Date().getFullYear(), new Date().getMonth(), new Date().getDate());
                          const sessionCount = availableSessionDates.get(cell.dateStr) || 0;
                          const hasSession = sessionCount > 0;
                          
                          return (
                            <button
                              key={idx}
                              type="button"
                              onClick={() => handleSelectDay(cell.dateStr)}
                              disabled={!hasSession}
                              title={hasSession ? `${sessionCount} ${sessionCount === 1 ? 'session' : 'sessions'}` : 'No sessions'}
                              className={`relative py-1.5 text-center text-[11px] font-semibold rounded-lg transition-all ${
                                !hasSession
                                  ? 'cursor-not-allowed text-slate-300 opacity-55'
                                  : isSelected
                                    ? 'bg-brand-blue text-white shadow-sm font-bold scale-105'
                                    : isToday
                                      ? 'bg-brand-blue-light/50 border border-brand-blue/30 text-brand-blue hover:bg-brand-blue/10'
                                      : cell.isCurrentMonth
                                        ? 'cursor-pointer bg-blue-50/70 text-brand-blue hover:bg-blue-100'
                                        : 'cursor-pointer text-blue-400 hover:bg-blue-50'
                              }`}
                            >
                              {cell.day}
                              {hasSession && !isSelected && (
                                <span className="absolute bottom-0.5 left-1/2 h-1 w-1 -translate-x-1/2 rounded-full bg-brand-blue" />
                              )}
                            </button>
                          );
                        })}
                      </div>
                    </FloatingPanel>
                  )}
                </div>
              </div>
            )}

            {/* Session select */}
            {selectedCourseId && (
              <div className="space-y-1 relative pt-2 border-t border-slate-100">
                <label className="text-[10px] font-bold text-slate-400 uppercase tracking-wider">Class Session Log</label>
                
                {isSessionDropdownOpen && (
                  <div 
                    className="fixed inset-0 z-30" 
                    onClick={() => setIsSessionDropdownOpen(false)} 
                  />
                )}
                
                <div className={`relative ${isSessionDropdownOpen ? 'z-50' : 'z-45'}`}>
                  <button
                    key={`attendance-session-trigger-${selectedSessionId || 'empty'}`}
                    type="button"
                    onClick={() => {
                      setIsCourseDropdownOpen(false);
                      setIsGroupDropdownOpen(false);
                      setIsCalendarOpen(false);
                      setIsSessionDropdownOpen(!isSessionDropdownOpen);
                    }}
                    className="w-full py-2.5 text-left flex items-center justify-between bg-slate-50 border border-slate-200 rounded-xl px-4 text-xs font-semibold text-slate-700 hover:bg-slate-100/50 transition-all cursor-pointer"
                  >
                    <span key={`attendance-session-label-${selectedSessionId || 'empty'}`} className="truncate">
                      {selectedSessionLabel}
                    </span>
                    <ChevronDown className="h-4 w-4 text-slate-400 shrink-0 ml-2" />
                  </button>
                  
                  {isSessionDropdownOpen && groupSessions.length > 0 && (
                    <FloatingPanel className="absolute left-0 right-0 mt-1.5 max-h-60 overflow-y-auto bg-white/95 backdrop-blur-md border border-slate-200 rounded-xl shadow-lg z-50 animate-in fade-in duration-100">
                      {groupSessions.map((s) => (
                        <button
                          key={s.id}
                          type="button"
                          onClick={() => {
                            setSelectedSessionId(s.id.toString());
                            setIsSessionDropdownOpen(false);
                          }}
                          className={`group w-full text-left px-4 py-2.5 text-xs text-slate-705 hover:bg-brand-blue hover:text-white transition-all flex flex-col gap-0.5 border-b border-slate-100 last:border-b-0 cursor-pointer ${
                            selectedSessionId === s.id.toString() ? 'bg-slate-50 font-bold' : ''
                          }`}
                        >
                          <span className="font-semibold text-slate-800 group-hover:text-white transition-colors">
                            {classTime(s) ? new Date(classTime(s)).toLocaleDateString() : 'Date not recorded'} · {classTypeLabel(s)}
                          </span>
                          <span className="text-[10px] text-slate-500 group-hover:text-white/80 transition-colors">
                            {groupLabel(s.class_group)} · {classTimeRange(s)} · {classStatus(s)}
                          </span>
                        </button>
                      ))}
                    </FloatingPanel>
                  )}
                </div>
              </div>
            )}
          </div>
        </div>

        {/* Right Side: Student List Table (Span 3) */}
        <div className="lg:col-span-3 space-y-4">
          
          {/* Roster Controls Header */}
          <div className="flex flex-col sm:flex-row items-center justify-between gap-3 bg-white border border-slate-200/50 rounded-2xl p-4">
            {/* Search */}
            <div className="relative w-full sm:max-w-xs">
              <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-slate-400" />
              <TextInput showCounter={false}
                type="text"
                placeholder="Search student code or name..."
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                className="w-full pl-9 pr-4 py-2 border border-slate-200 rounded-xl text-xs focus:outline-none focus:border-brand-blue transition-all"
              />
            </div>
            
            <div className="text-[10px] font-semibold text-slate-400 font-sans uppercase tracking-wider">
               Roster Date: {(selectedDate ? new Date(`${selectedDate}T00:00:00`) : new Date()).toLocaleDateString(undefined, { weekday: 'long', year: 'numeric', month: 'long', day: 'numeric' })}
            </div>
          </div>

          {/* Student Table */}
          <div className="uipro-card bg-white overflow-hidden p-0">
            <div className="overflow-x-auto">
              <table className="w-full text-left border-collapse">
                <thead>
                  <tr className="border-b border-slate-100 text-[10px] font-bold text-slate-400 uppercase tracking-wider">
                    {/* 1. Checkbox */}
                    <th className="py-4 px-6 text-center w-16">
                      <label className="inline-flex items-center justify-center cursor-pointer">
                        <input
                          type="checkbox"
                          disabled={!selectedSessionId}
                          checked={filteredRecords.length > 0 && filteredRecords.every(r => r.status === 'present')}
                          onChange={handleSelectAllToggle}
                          className="sr-only"
                        />
                        <div className={`w-5 h-5 rounded-lg border flex items-center justify-center transition-all ${
                          filteredRecords.length > 0 && filteredRecords.every(r => r.status === 'present')
                            ? 'bg-brand-blue border-brand-blue text-white shadow-xs scale-105'
                            : 'bg-slate-50 border-slate-200 text-transparent hover:border-slate-350 hover:bg-slate-100/50'
                        }`}>
                          <Check className="h-3.5 w-3.5 stroke-[3]" />
                        </div>
                      </label>
                    </th>
                    {/* 2. Student ID */}
                    <th className="py-4 px-6">Student ID</th>
                    {/* 3. Student Info */}
                    <th className="py-4 px-6">Student Info</th>
                    {/* 4. Class Session */}
                    <th className="py-4 px-6 text-center">Class Session</th>
                    {/* 5. Check-in Time */}
                    <th className="py-4 px-6 text-center">Check-in Time</th>
                    {/* 6. Device IP */}
                    <th className="py-4 px-6 text-center">Device IP</th>
                    {/* 7. Status */}
                    <th className="py-4 px-6 text-center">Status</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-50 text-xs text-slate-700">
                  {selectedCourseId === '' ? (
                    <tr>
                      <td colSpan={7} className="py-12 text-center text-slate-400 font-semibold uppercase tracking-wider">
                        Please select a subject course to view the attendance roster.
                      </td>
                    </tr>
                  ) : selectedSessionId === '' ? (
                    <tr>
                      <td colSpan={7} className="py-12 text-center text-slate-400/80 font-semibold uppercase tracking-wider p-6">
                        <div className="flex flex-col items-center gap-2">
                          <AlertTriangle className="h-6 w-6 text-amber-500" />
                          {selectedDate ? (
                            <>
                              <span>No class sessions found on {new Date(selectedDate + 'T00:00:00').toLocaleDateString()}.</span>
                              <span className="text-[10px] text-slate-400 normal-case font-medium">Try choosing a different date or clear the filter.</span>
                            </>
                          ) : (
                            <>
                              <span>{sessions.length === 0 && !loadingSessions ? 'You have no classes in this course yet.' : 'No class sessions found for this course group.'}</span>
                              <span className="text-[10px] text-slate-400 normal-case font-medium">{sessions.length === 0 && !loadingSessions ? 'Classes you teach appear here once they are opened or held.' : 'Please launch an active session from the dashboard first.'}</span>
                            </>
                          )}
                        </div>
                      </td>
                    </tr>
                  ) : filteredRecords.length === 0 ? (
                    <tr>
                      <td colSpan={7} className="py-12 text-center text-slate-400 font-semibold uppercase tracking-wider">
                        No students match this query.
                      </td>
                    </tr>
                  ) : (
                    filteredRecords.map((record) => {
                      const isPresent = record.status === 'present';
                      // The selected class's own date, type and scheduled time (a replacement's too), never the course's lecture slot.
                      const currentSession = selectedSession;
                      const when = currentSession && classTime(currentSession)
                        ? new Date(classTime(currentSession)).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
                        : '';
                      const sessionDateTimeStr = currentSession
                        ? `${when || 'Date not recorded'} (${classTypeLabel(currentSession)} ${classTimeRange(currentSession)})`
                        : 'No date';

                      let statusBadgeClass = '';
                      let statusText = '';
                      if (record.status === 'present') {
                        statusBadgeClass = 'bg-emerald-50 text-emerald-600 border border-emerald-200/50';
                        statusText = 'Present';
                      } else if (record.status === 'leave') {
                        statusBadgeClass = 'bg-slate-100 text-slate-600 border border-slate-200/50';
                        statusText = 'On Leave';
                      } else if (record.status === 'absent') {
                        statusBadgeClass = 'bg-rose-50 text-rose-600 border border-rose-200/50';
                        statusText = 'Absent';
                      } else {
                        statusBadgeClass = 'bg-amber-50 text-amber-600 border border-amber-200/50';
                        statusText = 'Pending';
                      }

                      return (
                        <tr key={record.studentId} className="hover:bg-slate-50/50 transition-colors">
                          {/* 1. Checkbox Status */}
                          <td className="py-4 px-6 text-center">
                            <label className="inline-flex items-center justify-center cursor-pointer">
                              <input
                                type="checkbox"
                                checked={isPresent}
                                onChange={() => isPresent ? handleMarkAbsent(record.studentId) : handleMarkPresent(record.studentId)}
                                className="sr-only"
                              />
                              <div className={`w-5 h-5 rounded-lg border flex items-center justify-center transition-all ${
                                isPresent
                                  ? 'bg-brand-blue border-brand-blue text-white shadow-xs scale-105'
                                  : 'bg-slate-50 border-slate-200 text-transparent hover:border-slate-350 hover:bg-slate-100/50'
                              }`}>
                                <Check className="h-3.5 w-3.5 stroke-[3]" />
                              </div>
                            </label>
                          </td>

                          {/* 2. Student ID */}
                          <td className="py-4 px-6 font-mono font-semibold text-slate-500">
                            {record.studentCode}
                          </td>

                          {/* 3. Student Info (Name, Hover Tooltip, Click to Copy) */}
                          <td className="py-4 px-6">
                            <div className="flex items-center gap-3">
                              <div className="w-8 h-8 rounded-full bg-slate-100 text-brand-blue border border-slate-200/50 flex items-center justify-center font-bold">
                                {record.studentName.charAt(0).toUpperCase()}
                              </div>
                              <div className="relative group inline-block">
                                <span
                                  onClick={() => handleCopyEmail(record.studentEmail, record.studentId)}
                                  className="font-extrabold text-slate-800 leading-tight hover:text-brand-blue transition-colors cursor-pointer"
                                >
                                  {record.studentName}
                                </span>
                                {/* Tooltip */}
                                <div className="absolute left-0 bottom-full mb-1.5 hidden group-hover:block z-10 bg-slate-800 text-white text-[9.5px] rounded-lg px-2.5 py-1.5 shadow-md whitespace-nowrap font-sans font-medium transition-opacity">
                                  {copiedStudentId === record.studentId ? 'Copied email!' : `Click to copy: ${record.studentEmail || 'No email'}`}
                                </div>
                              </div>
                            </div>
                          </td>

                          {/* 4. Class Session */}
                          <td className="py-4 px-6 text-center font-semibold text-slate-500">
                            {sessionDateTimeStr}
                          </td>

                          {/* 5. Check-in Time */}
                          <td className="py-4 px-6 text-center font-mono text-slate-600">
                            {formatDateTime(record.markedAt)}
                          </td>

                          {/* 6. Device IP */}
                          <td className="py-4 px-6 text-center font-mono text-slate-500">
                            {isPresent ? (record.deviceIp || 'Staff Manual') : '—'}
                          </td>

                          {/* 7. Status */}
                          <td className="py-4 px-6 text-center">
                            <span className={`inline-block rounded-full px-2.5 py-0.5 font-bold uppercase tracking-wider text-[9px] ${statusBadgeClass}`}>
                                {statusText}
                            </span>
                          </td>
                        </tr>
                      );
                    })
                  )}
                </tbody>
              </table>
            </div>
          </div>
        </div>

      </div>

    </div>
  );
};
