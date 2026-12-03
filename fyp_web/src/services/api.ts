import axios from 'axios';
import { browserId, deviceName } from '../utils/deviceIdentity';

// Base URL is injected at build time via Vite env (VITE_API_BASE_URL).
const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || 'http://localhost:8003';
export type RecordPage<T> = { items: T[]; total: number; page: number; per_page: number; stats: Record<string, number>; focus?: { id: string; found: boolean } };
export type RecordPageQuery = { page: number; per_page: number; search?: string; status?: string; category?: string; submitted_from?: string; submitted_to?: string; focus_id?: string };
/** One assistant reply. steps: what the server did for it (shown under "Thinking"); never stored with the chat. */
/** A structured answer: rows are already limited and scoped by the server; total is the count before the limit. */
export type AnswerTable = { columns: Array<{ key: string; label: string }>; rows: Array<Array<string | number | null>>;
  total: number; truncated: boolean; sort?: string | null };
export type AnswerScope = { semester?: string | null; courses: string[]; groups: string[] };
export type NaturalAnswer = { answer: string; success: boolean; row_count: number; session_id?: string | null;
  suggestions?: string[]; steps?: string[];
  request_id?: string | null; table?: AnswerTable | null; scope?: AnswerScope | null };

export const api = axios.create({
  baseURL: API_BASE_URL,
  headers: {
    'Content-Type': 'application/json',
  },
});

// Attach Authorization Token to requests
api.interceptors.request.use((config) => {
  const token = sessionStorage.getItem('auth_token');
  if (token && !config.headers.Authorization) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
}, (error) => {
  return Promise.reject(error);
});

// Short-lived, user-scoped cache. sessionStorage survives refreshes but is cleared
// when the tab/session ends, so authenticated data is never shared across accounts.
type ApiCacheEntry = { data: any; timestamp: number };
const apiCache = new Map<string, ApiCacheEntry>();
const pendingGets = new Map<string, Promise<any>>();
let cacheGeneration = 0;
const CACHE_TTL = 60000;
const CACHE_PREFIX = 'sas_api_cache:';
const NO_CLIENT_CACHE = ['/sessions', '/students/me/active-sessions', '/students/me/attendance', '/students/me/attendance-sessions', '/lecturers/me/dashboard-summary', '/admin/sessions'];

const cacheScope = () => {
  try {
    const user = JSON.parse(sessionStorage.getItem('auth_user') || '{}');
    return String(user.user_id || 'public');
  } catch {
    return 'public';
  }
};

const isRealtimeUrl = (url: string) => NO_CLIENT_CACHE.some(path => url === path || url.startsWith(`${path}/`));
const storageKey = (key: string) => `${CACHE_PREFIX}${key}`;

export const clearApiCache = () => {
  cacheGeneration++;
  apiCache.clear();
  pendingGets.clear();
  for (let index = sessionStorage.length - 1; index >= 0; index--) {
    const key = sessionStorage.key(index);
    if (key?.startsWith(CACHE_PREFIX)) sessionStorage.removeItem(key);
  }
};

// Helper to handle cached GET requests
export const cachedGet = async (url: string, params?: any): Promise<any> => {
  if (isRealtimeUrl(url)) {
    return (await api.get(url, { params })).data;
  }

  const cacheKey = JSON.stringify({ scope: cacheScope(), url, params });
  let cached = apiCache.get(cacheKey);
  if (!cached) {
    try {
      const stored = sessionStorage.getItem(storageKey(cacheKey));
      cached = stored ? JSON.parse(stored) as ApiCacheEntry : undefined;
      if (cached) apiCache.set(cacheKey, cached);
    } catch {
      cached = undefined;
    }
  }
  if (cached && (Date.now() - cached.timestamp < CACHE_TTL)) {
    return cached.data;
  }

  const pending = pendingGets.get(cacheKey);
  if (pending) return pending;

  const generation = cacheGeneration;
  const request = api.get(url, { params, ...(url === '/auth/me' ? { timeout: 15000 } : {}) }).then(response => {
    // A response started before logout or a save must not restore stale cache.
    if (generation !== cacheGeneration) return response.data;
    const entry = { data: response.data, timestamp: Date.now() };
    apiCache.set(cacheKey, entry);
    try {
      sessionStorage.setItem(storageKey(cacheKey), JSON.stringify(entry));
    } catch {
      // Storage can be unavailable or full; the in-memory cache still works.
    }
    return response.data;
  }).finally(() => {
    if (pendingGets.get(cacheKey) === request) pendingGets.delete(cacheKey);
  });
  pendingGets.set(cacheKey, request);
  return request;
};

// Invalidate both cache layers whenever a mutation succeeds.
api.interceptors.response.use(
  (response) => {
    const method = response.config.method?.toUpperCase();
    if (method && ['POST', 'PUT', 'PATCH', 'DELETE'].includes(method)) {
      clearApiCache();
    }
    return response;
  },
  (error) => {
    const current = sessionStorage.getItem('auth_token');
    const status = error.response?.status;
    if (current && error.config?.headers?.Authorization === `Bearer ${current}` &&
      !error.config?.url?.startsWith('/auth/login') &&
      (status === 401 || (status === 403 && String(error.response?.data?.detail).includes('suspended or inactive')))) {
      window.dispatchEvent(new CustomEvent('sas-session-ended', { detail: current }));
    }
    // FastAPI 422 returns detail as an array of error objects. Rendering that
    // straight into JSX crashes React ("Objects are not valid as a React child"),
    // so flatten it to a string before any caller touches it.
    const detail = error.response?.data?.detail;
    if (detail && typeof detail !== 'string') {
      error.response.data.detail = (Array.isArray(detail) ? detail : [detail])
        .map((d: any) => {
          if (typeof d === 'string') return d;
          const field = Array.isArray(d?.loc) ? d.loc.filter((p: any) => p !== 'body').join('.') : '';
          return field ? `${field}: ${d?.msg ?? ''}` : (d?.msg ?? JSON.stringify(d));
        })
        .join('; ');
    }
    return Promise.reject(error);
  }
);

// Define data models supporting both integer and UUID string IDs
export interface Course {
  semester_id?: string | null;
  semester?: AcademicSemester | null;
  id: number | string;
  course_name: string;
  course_code: string;
  lecturer_id: number | string | null;
  lecturer_name?: string | null;
  programme_id?: number | string | null;
  programme_name?: string | null;
  meeting_id?: string | null;
  schedule_day?: string | null;
  schedule_start?: string | null;
  schedule_end?: string | null;
  schedule_room?: string | null;
  role?: string | null;
  class_group?: string | null;
  course_id?: number | string | null;
  attendance_rate?: number | null;
}

export interface Student {
  id: number | string;
  name: string;
  student_code: string;
  is_face_registered: boolean;
  programme_id?: number | string | null;
}

export interface Enrolment {
  id: number | string;
  student_id: number | string;
  student_name?: string;
  student_code?: string;
  course_id: number | string;
  course_code?: string;
  course_name?: string;
  semester: string;
  class_group: string;
}

export type LookupKind = 'students' | 'staff' | 'programmes' | 'courses';
export type RecordKind = 'programmes' | 'courses' | 'assignments' | 'students';
export type ProgrammeRecord = { id: string; code: string; name: string; student_count: number; course_count: number };
export type CourseRecord = { id: string; course_code: string; course_name: string; lecturer_id: string | null; programme_id: string | null; programme_code: string | null; programme_name: string | null; semester: AcademicSemester | null; enrolment_count: number; session_count: number };
export type AssignmentRecord = { id: string; lecturer_id: string; lecturer_name: string; staff_id: string; course_id: string; course_code: string; course_name: string; roles: { id: string; role: string }[];
  /** When the assignment applies: its course's semester and whether it is running (null when the course has no semester yet). */
  semester?: { name: string; status: string; start_date: string; end_date: string } | null };
/** What removing teaching roles would change, read before anything is deleted. */
export type RoleImpact = { roles: string[]; slots_removed: { role: string; class_group: string | null; day: string; start: string; end: string; room: string }[];
  lectures_left_without_lecturer: number; completed_classes_kept: number; attendance_records_kept: number; classes_in_progress: number; blocked: boolean };
export type StudentRecord = { id: string; name: string; student_code: string; programme_id: string | null; programme_code: string | null; programme_name: string | null;
  enrolments: { id: string; course_id: string; course_code: string; course_name: string; class_group: string; semester_name: string | null; status: 'active' | 'upcoming' | 'ended' | 'undated' }[] };
export type AllocationCheck = { groups: { group: string; count: number; full: boolean }[]; semester: AcademicSemester | null; programme_group?: string | null };
/** Programme groups across semesters (GROUP-ROLLOVER-01). */
export type GroupPerson = { student_id: string; student_code: string; name: string };
export type GroupPreview = {
  source: AcademicSemester; target: AcademicSemester; blocking: string[]; capacity: number; note: string;
  groups: { group: string; already: number; returning: number; new: number; total: number }[];
  proposals: (GroupPerson & { class_group: string; reason: 'returning' | 'new' })[];
  already_placed: (GroupPerson & { class_group: string })[]; review: (GroupPerson & { reason: string })[];
};
export type GroupSaveResult = { saved: number; already: number; skipped: (Partial<GroupPerson> & { reason: string })[] };
export type GroupRoster = {
  semester: AcademicSemester; capacity: number; read_only: boolean; unplaced: GroupPerson[];
  groups: { group: string; count: number; members: (GroupPerson & { recorded: boolean })[] }[]; review: (GroupPerson & { groups: string[] })[];
};
export type GroupChange = {
  scope: 'programme' | 'course'; student: GroupPerson; from: string | null; to: string; saved: boolean;
  courses_moving?: string[]; courses_unchanged?: string[]; course_code?: string; programme_group?: string | null;
};
export type LookupPage<T> = { items: T[]; has_more: boolean };
export type LookupStudent = { id: string; name: string; student_code: string; email: string; programme_id: string | null; programme_code: string | null; current_enrolled: boolean };
export type LookupStaff = { id: string; name: string; staff_id: string; email: string; role: string };
export type LookupProgramme = { id: string; code: string; name: string };
export type LookupCourse = { id: string; course_code: string; course_name: string; programme_id: string | null; semester_id: string | null; semester: AcademicSemester | null; enrolled: boolean };

export interface Programme {
  id: number | string;
  name: string;
  code: string;
}

export interface AcademicSemester {
  id: string;
  programme_id: string;
  name: string;
  start_date: string;
  end_date: string;
  status: 'upcoming' | 'active' | 'ended';
  course_ids?: string[];
}
/** Read-only plan for carrying a semester's courses into a later one. `ready` is false while the system has no safe way to apply it. */
export type RolloverCourse = {
  course_id: string; course_code: string; course_name: string;
  lecturer: { name: string; active: boolean } | null; staff: { name: string; role: string; active: boolean }[];
  groups: { group: string; students: number }[]; students: number; unassigned_students: number; students_eligible: number; students_without_active_account: number;
  would_copy: { staff: number; groups: number }; issues: string[]; status: 'clear' | 'needs_attention';
};
export type RolloverPreview = {
  source: AcademicSemester & { programme: { code: string; name: string } | null }; target: AcademicSemester & { programme: { code: string; name: string } | null };
  ready: boolean; limitation: string; blocking: string[]; warnings: string[]; retained: string[]; never_copied: string[]; fingerprint: string;
  totals: { source_courses: number; selected: number; needing_attention: number; students: number };
  courses: RolloverCourse[]; not_included: { course_id: string; course_code: string | null; reason: string }[];
};
export type SemesterWrite = Pick<AcademicSemester, 'programme_id' | 'name' | 'start_date' | 'end_date'> & { course_ids: string[] };
/** One row of the semester list: authorised metadata from the semester records, with whether its timetable may be opened and why not. */
export type TimetableSemester = AcademicSemester & {
  state: 'current' | 'upcoming' | 'ended';
  programme: { code: string; name: string } | null;
  course_count: number; class_count: number;
  can_view: boolean; block_reason: string | null;
  /** The server's clock (UTC), so the page does not trust a wrong device clock. */
  server_time?: string;
  /** Admin only: the chosen course this row and its counts are for. */
  course_id?: string; course_code?: string; course_name?: string;
};
/** An admin's programme and course choice, sent with every admin timetable read so the server can check they belong together. */
export type TimetableFilter = { programmeId: string; courseId: string };
/** An admin's timetable choice: a programme, optionally narrowed to one of its courses (no course = every course in the programme). */
export type TimetableScope = { programmeId: string; courseId?: string };
export type AcademicCalendar = { server_time: string; timezone: string; courses: { course_id: string; course_code: string; semester: AcademicSemester | null; programme?: { code: string; name: string } | null }[] };

export interface CourseStaffAssignment {
  id: number | string;
  course_id: number | string;
  course_code: string;
  course_name: string;
  lecturer_id: number | string;
  lecturer_name: string;
  role: 'Lecturer' | 'Tutor' | 'Practical';
}

export interface RiskScore {
  id: number | string;
  student_id: number | string;
  student_name?: string;
  student_code?: string;
  course_id: number | string;
  course_code?: string;
  course_name?: string;
  risk_score: number | null;
  risk_label: 'low' | 'medium' | 'high' | null;
  attendance_rate: number | null;
  assessment_source: 'Plan Incomplete' | 'No Attendance Data' | 'Observing' | 'Guaranteed High' | 'Guaranteed Low' | 'ML Prediction' | 'Model Unavailable' | 'Pending Teaching Completion' | 'Final Attendance Met' | 'Final Attendance Below Minimum';
  risk_factors?: string | null;
  updated_at?: string | null;
}

export interface AlertLog {
  id: number | string;
  student_id: number | string;
  student_name?: string;
  course_id: number | string;
  course_code?: string;
  alert_type: string;
  email_body: string;
  triggered_by: string;
  triggered_at: string;
  sent_at?: string | null;
  /** pending | accepted | failed; null for rows from before real sending (recorded only, never emailed). */
  delivery_status?: 'pending' | 'accepted' | 'failed' | null;
  failure_code?: string | null;
}

export interface ActiveSession {
  id: number | string;
  course_id: number | string;
  course_name?: string;
  course_code?: string;
  opened_at?: string;
  closed_at?: string;
  is_open: boolean;
  class_group: string;
  meeting_id?: number | string | null;
  scheduled_start?: string | null;
  scheduled_end?: string | null;
  status?: 'scheduled' | 'open' | 'completed' | 'cancelled' | 'needs_attention';
  room?: string | null;
  cancel_reason?: string | null;
  replacement_for_session_id?: number | string | null;
  /** Class type: the class's own meeting role (a replacement reports its original's); null when not recorded. */
  role?: string | null;
}

export interface TodayClass extends ActiveSession {
  course_name: string;
  course_code: string;
  role: string;
  escalated?: boolean;
}

export interface LecturerDashboardSummary {
  profile: {
    name: string;
    staff_id: string;
    email: string;
    role: 'Lecturer';
    avatar_url?: string | null;
    joined_at?: string | null;
  };
  total_enrolled: number;
  active_sessions: number;
  my_courses: number;
  roster_classes: number;
}

export interface AnalyticsOverview {
  courses: Array<{ id: string | number; code: string; name: string }>;
  selected_course_id: string | number | null;
  summary: {
    enrolled_students?: number;
    average_attendance?: number | null;
    at_risk_students?: number;
    completed_classes?: number;
    tracked_classes?: number;
  };
  weekly: Array<{ week: string; rate: number | null; classes: number; tracked_classes: number }>;
  weekdays: Array<{ day: string; rate: number | null; classes: number }>;
  groups: Array<{ group: string; students: number; completed_classes: number; attendance_rate: number | null }>;
  verification: Array<{ name: string; count: number }>;
}

export interface StudentAttendance {
  student_id: number | string;
  student_name: string;
  student_code: string;
  status: 'present' | 'absent' | 'leave';
  marked_at: string | null;
  confidence_score: number | null;
  source_ip?: string | null;
  network_verified?: boolean | null;
  verify_detail?: string | null;
}

export interface SessionAttendanceDetail {
  session_id: number | string;
  course_name: string;
  course_code: string;
  class_group: string;
  is_open: boolean;
  attendance_list: StudentAttendance[];
}

export interface Announcement {
  id: number | string;
  title: string;
  content: string;
  faculty: string;
  department: string;
  created_at: string;
  is_draft: boolean;
  priority: 'High' | 'Medium' | 'Low';
  publisher: string;
  image_base64?: string | null;
  publish_start?: string | null;
  publish_end?: string | null;
  target_scope: 'all' | 'programme' | 'course';
  target_role: 'all' | 'students' | 'staff';
  target_programme_code?: string | null;
  target_course_code?: string | null;
  target_audience?: string | null;
  creator_user_id?: string | null;
  target_group?: string | null;
  attachment_name?: string | null;
  attachment_mime_type?: string | null;
  attachment_size?: number | null;
  external_link?: string | null;
  recipient_count?: number;
}

export interface CourseAnnouncementOption {
  id: string;
  course_code: string;
  course_name: string;
  groups: string[];   // the groups this person may notify
  all_groups: boolean;   // a Lecture assignment: may notify every group
}

export interface AdminStudent {
  id: number | string;
  user_id: number | string;
  name: string;
  student_code: string;
  is_face_registered: boolean;
  email: string;
  programme_id?: number | string | null;
}

export interface AdminStaff {
  id: number | string;
  user_id: number | string;
  name: string;
  staff_id: string;
  email: string;
  role?: string;
}

export interface StaffDetails {
  identity: { lecturer_id: string; user_id: string | null; name: string; staff_id: string; email: string | null; staff_role: string | null; avatar_url: string | null };
  account: {
    account_role: string; status: string; created_at: string | null; last_login_at: string | null;
    recovery_email: string | null; recovery_email_verified: boolean;
  } | null;
  courses: { code: string; name: string; roles: string[] }[];
}

export interface FaceRegistration {
  is_face_registered: boolean;
  registration_version: string | null;
}

export interface StudentDetails {
  identity: { student_id: string; user_id: string | null; name: string; student_code: string; email: string | null; avatar_url: string | null };
  account: {
    account_role: string; status: string; created_at: string | null; last_login_at: string | null;
    recovery_email: string | null; recovery_email_verified: boolean;
  } | null;
  programme: { code: string; name: string } | null;
  courses: { code: string; name: string; semester: string | null; class_group: string | null }[];
  face: { is_registered: boolean; registration_version: string | null; sample_count: number | null; updated_at: string | null; photo_available: boolean };
}

export interface AdminSession {
  scheduled_start?: string | null;
  scheduled_end?: string | null;
  class_status?: string;
  id: number | string;
  course_id: number | string;
  course_code: string;
  course_name: string;
  lecturer_name: string;
  /** This class's own role (Lecture, Tutor or Practical) when known. */
  lecturer_role?: string | null;
  /** Every teaching role the staff member holds in this course (Lecturer, Tutor, Practical). */
  lecturer_roles?: string[];
  class_group: string;
  opened_at: string | null;
  closed_at: string | null;
  is_open: boolean;
  status?: string;
}

export interface AdminAttendanceRecord {
  student_id: number | string;
  student_name: string;
  student_code: string;
  status: 'present' | 'absent' | 'leave' | 'unmarked' | 'mc_pending' | 'mc_approved' | 'mc_rejected';
  method?: string | null;
  marked_at: string | null;
  confidence_score: number | null;
  wifi_verified: boolean;
  liveness_passed: boolean;
}

export interface AdminSessionAttendanceResponse {
  scheduled_start?: string | null;
  scheduled_end?: string | null;
  opened_at?: string | null;
  closed_at?: string | null;
  class_status?: string;
  session_id: number | string;
  course_name: string;
  course_code: string;
  class_group: string;
  is_open: boolean;
  attendance_list: AdminAttendanceRecord[];
}

export interface CampusNetwork {
  id: number | string;
  label: string;
  cidr: string | null;
  ssid: string | null;
  bssid_prefix: string | null;
  subnet_range?: string | null;   // the router's local Wi-Fi range; cidr is its ISP public address
  gateway_ip?: string | null;
  is_active: boolean;
}

export type SecuritySettings = Record<string, string>;

export interface StudentProfile {
  id: number | string;
  user_id: number | string;
  name: string;
  student_code: string;
  is_face_registered: boolean;
  email: string;
  programme_id: number | string | null;
  programme_name: string | null;
}

export interface StudentEnrolmentDetail {
  id: number | string;
  student_id: number | string;
  course_id: number | string;
  course_code: string;
  course_name: string;
  semester: string;
  class_group: string;
  meeting_id?: string | null;
  schedule_day: string | null;
  schedule_start: string | null;
  schedule_end: string | null;
  schedule_room: string | null;
  attendance_rate?: number;
}

export interface StudentAttendanceRecord {
  id: number | string;
  session_id: number | string;
  course_id: number | string | null;
  course_code: string;
  course_name: string;
  status: 'present' | 'absent' | 'leave';
  marked_at: string | null;
  confidence_score: number | null;
  network_verified: boolean | null;
}

export interface MedicalLeaveRecord {
  id: string;
  course_id: string | null;  // null = date-based leave covering every enrolled course
  course_code: string | null;
  course_name: string;
  class_group: string;
  start_date: string;
  end_date: string;
  reason: string;
  file_name: string;
  file_type: string;
  file_size: number;
  status: 'pending' | 'approved' | 'rejected' | 'cancelled';
  remarks?: string | null;
  submitted_at: string;
}

export interface StudentAttendanceSession {
  session_id: number | string;
  course_id: number | string;
  course_code: string;
  course_name: string;
  class_group: string;
  class_type: string;
  room: string | null;
  staff_name: string;
  staff_role: string;
  status: 'present' | 'absent' | 'leave' | string;
  taken_by: string;
  taken_at: string | null;
  network_ip: string | null;
  device_ip: string | null;
  device_id: string | null;
  opened_at: string | null;
  closed_at: string | null;
  week_number: number;
  scheduled_start?: string | null;
  contact_hours?: number;
}

export interface StudentActiveSession {
  id: number | string;
  course_id: number | string;
  course_name: string;
  course_code: string;
  class_group: string;
  opened_at: string | null;
  scheduled_start: string | null;
  scheduled_end: string | null;
  room: string | null;
  is_replacement: boolean;
  is_open: boolean;
  already_checked_in: boolean;
}

/** The server's single suggestion for what a student should do next. */
export interface StudentNextAction {
  action: 'check_in' | 'register_face' | 'verify_email' | 'view_next_class' | 'none';
  reason?: 'no_upcoming_class' | 'no_enrolment';
  checked_in: number; waiting: number; face_registered: boolean; email_verified: boolean;
  session: { id: string; course_id: string; course_code: string; course_name: string; class_group: string; scheduled_start: string | null; scheduled_end: string | null; room: string | null; checkin_state?: 'eligible' | 'waiting' } | null;
  next_class: { course_id: string; course_code: string; course_name: string; role: string; room: string | null; day: string; start: string; end: string; starts_at_local: string; meeting_id: string } | null;
}

export const apiService = {
  studentFeedbackPage: async (params: RecordPageQuery, signal?: AbortSignal): Promise<RecordPage<StudentFeedbackReport>> =>
    (await api.get('/students/me/feedback/page', { params, signal, timeout: 15000 })).data,
  studentMedicalPage: async (params: RecordPageQuery, signal?: AbortSignal): Promise<RecordPage<MedicalLeaveRecord>> =>
    (await api.get('/students/me/medical-leave/page', { params, signal, timeout: 15000 })).data,
  adminFeedbackPage: async (params: RecordPageQuery, signal?: AbortSignal): Promise<RecordPage<StudentFeedbackReport>> =>
    (await api.get('/admin/reports/feedback/page', { params, signal, timeout: 15000 })).data,
  adminMedicalPage: async (params: RecordPageQuery, signal?: AbortSignal): Promise<RecordPage<MCReportItem>> =>
    (await api.get('/admin/reports/mc/page', { params, signal, timeout: 15000 })).data,
  // Real Backend Auth APIs
  // 9 s: inside the sign-in cover's 10 s limit, so a slow server normally ends as an error on the form.
  login: async (email: string, password: string, portal?: string, signal?: AbortSignal) => {
    const response = await api.post('/auth/login', { email, password, portal, browser_id: browserId() || undefined, device_name: await deviceName() },
      { timeout: 9000, signal });
    return response.data;
  },
  forgotPassword: async (schoolEmail: string) =>
    (await api.post('/auth/forgot-password', { school_email: schoolEmail }, { timeout: 15000 })).data,
  checkResetToken: async (token: string) =>
    (await api.post('/auth/reset-password/check', { token }, { timeout: 15000 })).data,
  resetPassword: async (token: string, newPassword: string) =>
    (await api.post('/auth/reset-password', { token, new_password: newPassword }, { timeout: 15000 })).data,
  requestRecoveryEmail: async (recoveryEmail: string) =>
    (await api.post('/auth/recovery-email/request', { recovery_email: recoveryEmail })).data,
  verifyRecoveryEmail: async (code: string) =>
    (await api.post('/auth/recovery-email/verify', { code })).data,
  /** Unlinks the signed-in student's own recovery email (and any waiting code or unused reset link). Safe to repeat. */
  removeRecoveryEmail: async () =>
    (await api.delete('/auth/recovery-email')).data as { message: string; recovery_email: null; recovery_email_verified: false },

  // Real Backend Session APIs
  openSession: async (courseId: number | string, classGroup: string = 'All') => {
    const response = await api.post<ActiveSession>('/sessions/open', {
      course_id: courseId,
      class_group: classGroup,
    });
    return response.data;
  },

  getTodayClasses: async (): Promise<TodayClass[]> => {
    const response = await api.get<TodayClass[]>('/sessions/today');
    return response.data;
  },

  getClassesNeedingAttention: async (): Promise<TodayClass[]> => {
    const response = await api.get<TodayClass[]>('/sessions/needs-attention');
    return response.data;
  },

  openTodayClass: async (classId: number | string): Promise<ActiveSession> => {
    const response = await api.post<ActiveSession>(`/sessions/${classId}/open`);
    return response.data;
  },

  markClassHeld: async (classId: number | string): Promise<ActiveSession> => {
    const response = await api.post<ActiveSession>(`/sessions/${classId}/held`);
    return response.data;
  },

  cancelClass: async (classId: number | string, reason: string): Promise<ActiveSession> => {
    const response = await api.post<ActiveSession>(`/sessions/${classId}/cancel`, { reason });
    return response.data;
  },

  arrangeReplacementClass: async (
    classId: number | string,
    data: { scheduled_start: string; scheduled_end: string; room: string },
  ): Promise<ActiveSession> => {
    const response = await api.post<ActiveSession>(`/sessions/${classId}/replacement`, data);
    return response.data;
  },

  getActiveSessions: async () => {
    try {
      return await cachedGet('/sessions/active');
    } catch (err) {
      console.warn("Backend connection failed or no sessions, returning empty list.");
      return [];
    }
  },

  getSessionAttendance: async (sessionId: number | string) => {
    const response = await api.get<SessionAttendanceDetail>(`/sessions/${sessionId}/attendance`);
    return response.data;
  },

  getCourseSessions: async (courseId: number | string): Promise<ActiveSession[]> => {
    return cachedGet(`/sessions/course/${courseId}/sessions`);
  },

  updateLecturerAttendance: async (sessionId: number | string, studentId: number | string, status: 'present' | 'absent'): Promise<any> => {
    const response = await api.put(`/sessions/attendance/${sessionId}/${studentId}`, { status });
    return response.data;
  },

  /** With onStep, the server streams one JSON line per real step and then the answer; a server that only answers with JSON still works. */
  /** Every question is answered on its own: no earlier turns or context are sent. */
  queryNatural: async (question: string, sessionId?: string, options?: {
    temporary?: boolean; signal?: AbortSignal; onStep?: (step: string) => void;
  }): Promise<NaturalAnswer> => {
    const path = options?.temporary ? '/query/temporary' : '/query/natural';
    const body = {
      question,
      session_id: sessionId || null,
      ...(options?.temporary ? { temporary: true } : {}),
    };
    if (!options?.onStep) return (await api.post(path, body, { signal: options?.signal })).data;
    let read = 0, final: NaturalAnswer | null = null, failure: { status?: number; detail?: string; request_id?: string } | null = null;
    const consume = (text: string, all: boolean) => {
      const end = all ? text.length : text.lastIndexOf('\n') + 1;
      for (const line of text.slice(read, end).split('\n')) {
        if (!line.trim()) continue;
        const event = JSON.parse(line);
        if (event.type === 'step') options.onStep?.(String(event.text));
        else if (event.type === 'answer') final = event;
        else if (event.type === 'error') failure = event;
      }
      read = Math.max(read, end);
    };
    const response = await api.post(path, body, {
      signal: options.signal, responseType: 'text',
      // JSON bodies (an older server's answer, and every error, which the interceptors read) are parsed as usual; only the stream stays text.
      transformResponse: [(data: string, headers) => {
        if (!String(headers?.['content-type'] || '').includes('application/json')) return data;
        try { return JSON.parse(data); } catch { return data; }
      }],
      headers: { Accept: 'application/x-ndjson, application/json' },
      onDownloadProgress: (progress) => consume(((progress.event as ProgressEvent | undefined)?.target as XMLHttpRequest | null)?.responseText || '', false),
    });
    if (typeof response.data !== 'string') return response.data;
    consume(response.data, true);
    if (failure) {
      const { status, detail, request_id } = failure as { status?: number; detail?: string; request_id?: string };
      throw Object.assign(new Error(detail || 'The AI Assistant is temporarily unavailable.'), { requestId: request_id, response: { status, data: { detail } } });
    }
    if (!final) throw new Error('The answer was cut off. Please try again.');
    return final;
  },

  getNaturalSessions: async (before?: string): Promise<{
    items: Array<{ id: string; title: string; updated_at: string }>;
    has_more: boolean; next_cursor: string | null;
  }> => (await api.get('/query/sessions', { params: { before, limit: 20 } })).data,

  /** Permanently deletes one of the caller's own saved chats (the server refuses anyone else's). */
  deleteNaturalSession: async (sessionId: string): Promise<void> => { await api.delete(`/query/sessions/${sessionId}`); },

  getNaturalHistory: async (options?: { before?: string; sessionId?: string; limit?: number }): Promise<{
    session_id: string | null;
    messages: Array<{ id: string; role: 'user' | 'assistant'; content: string; created_at: string;
      payload?: { table?: AnswerTable | null; scope?: AnswerScope | null } | null }>;
    has_more: boolean;
    next_cursor: string | null;
    /** What the chat's last answer showed (newest page only); null when no state was ever stored, which is not the same as an empty list. */
    suggestions?: string[] | null;
  }> => {
    const response = await api.get('/query/history', {
      params: {
        before: options?.before,
        session_id: options?.sessionId,
        limit: options?.limit ?? 30,
      },
    });
    return response.data;
  },

  getCourses: async (): Promise<Course[]> => {
    return cachedGet('/lecturers/me/courses');
  },

  /** One semester at a time, never cached: the server refuses anything but the caller's own current semester, and an old answer must not outlive that. */
  getLecturerTimetable: async (semesterId: string, signal?: AbortSignal, onDate?: string): Promise<Course[]> =>
    (await api.get('/lecturers/me/timetable', { params: { semester_id: semesterId, on_date: onDate }, signal })).data,
  // Students and staff send no filter; an admin must (the server refuses an admin read without them, and anyone else's forged one).
  getTimetableSemesters: async (filter?: TimetableScope, signal?: AbortSignal): Promise<TimetableSemester[]> =>
    (await api.get('/timetable/semesters', { params: filter && { programme_id: filter.programmeId, course_id: filter.courseId }, signal, timeout: 10000 })).data,
  getTimetableSemester: async (semesterId: string, filter?: TimetableScope, signal?: AbortSignal): Promise<TimetableSemester> =>
    (await api.get(`/timetable/semesters/${semesterId}`, { params: filter && { programme_id: filter.programmeId, course_id: filter.courseId }, signal, timeout: 10000 })).data,
  /** The admin timetable page's own option lists: uncached and abortable, so a slow answer can never replace a newer choice. */
  getTimetableProgrammes: async (signal?: AbortSignal): Promise<Programme[]> => (await api.get('/admin/programmes', { signal, timeout: 10000 })).data,
  getTimetableCourses: async (programmeId: string, signal?: AbortSignal): Promise<Course[]> =>
    (await api.get('/admin/courses', { params: { programme_id: programmeId }, signal, timeout: 10000 })).data,
  getMeetingSemester: async (meetingId: string, signal?: AbortSignal): Promise<TimetableSemester> => (await api.get(`/timetable/meetings/${meetingId}/semester`, { signal, timeout: 10000 })).data,

  getLecturerEnrolments: async (): Promise<Enrolment[]> => {
    return cachedGet('/lecturers/me/enrolments');
  },

  getLecturerDashboardSummary: async (): Promise<LecturerDashboardSummary> => {
    return cachedGet('/lecturers/me/dashboard-summary');
  },

  getStudents: async (): Promise<Student[]> => {
    const res = await cachedGet('/admin/students');
    return res.items;
  },

  getEnrolments: async (): Promise<Enrolment[]> => {
    return cachedGet('/admin/enrolments');
  },

  getRiskScores: async (): Promise<RiskScore[]> => {
    return (await api.get('/analytics/risk-scores')).data;
  },

  getPendingTeaching: async (signal: AbortSignal): Promise<{
    course_id: string; course_code: string; semester: string; class_group: string;
    outstanding_minutes: number; planned_minutes: number; reason: string;
  }[]> => (await api.get('/analytics/pending-teaching', { signal })).data,

  getAnalyticsOverview: async (courseId?: number | string): Promise<AnalyticsOverview> => {
    return cachedGet('/analytics/overview', courseId ? { course_id: courseId } : undefined);
  },

  getAlertLogs: async (): Promise<AlertLog[]> => {
    return (await api.get('/lecturers/me/alerts')).data;
  },

  previewManualAlert: async (studentId: number | string, courseId: number | string): Promise<
    Pick<RiskScore, 'attendance_rate' | 'risk_score' | 'risk_label' | 'risk_factors' | 'assessment_source' | 'updated_at'> &
    { assessment_token: string; email_body: string }
  > => (await api.post('/lecturers/me/alerts/preview', { student_id: studentId, course_id: courseId })).data,

  /** alertId is the logical warning identifier: reuse it for a retry so the provider and server never send twice. */
  triggerManualAlert: async (studentId: number | string, courseId: number | string, alertId: string, emailBody: string, assessmentToken?: string) => {
    const response = await api.post('/lecturers/me/alerts', {
      student_id: studentId,
      course_id: courseId,
      alert_id: alertId,
      email_body: emailBody,
      assessment_token: assessmentToken,
    }, { timeout: 20000 });
    return response.data;
  },

  runNightlyRiskScorerJob: async (): Promise<any> => {
    const response = await api.post('/analytics/recompute');
    return response.data;
  },

  // One small page of a server-side search for an admin picker (ACADEMIC-SEARCH-11). Never cached: every keystroke asks the server.
  adminLookup: async <T,>(kind: LookupKind, params: Record<string, string | number | undefined>, signal?: AbortSignal): Promise<LookupPage<T>> =>
    (await api.get(`/admin/lookup/${kind}`, { params, signal, timeout: 15000 })).data,

  // One page of an Academic Manager tab's record list, searched and paged on the server (ACADEMIC-UX-12). Never cached.
  adminRecords: async <T,>(kind: RecordKind, params: { search?: string; page: number; per_page: number }, signal?: AbortSignal): Promise<RecordPage<T>> =>
    (await api.get(`/admin/records/${kind}`, { params, signal, timeout: 15000 })).data,
  // The picked course's groups with seat counts.
  adminAllocationCheck: async (courseId: string, signal?: AbortSignal, studentId?: string): Promise<AllocationCheck> =>
    (await api.get('/admin/lookup/allocation', { params: { course_id: courseId, student_id: studentId }, signal, timeout: 15000 })).data,
  adminPreviewGroups: async (body: { source_semester_id: string; target_semester_id: string }, signal?: AbortSignal): Promise<GroupPreview> =>
    (await api.post('/admin/semesters/group-preview', body, { signal })).data,
  adminSaveGroups: async (semesterId: string, rows: { student_id: string; class_group: string }[]): Promise<GroupSaveResult> => {
    const response = await api.post(`/admin/semesters/${semesterId}/groups`, { rows });
    clearApiCache();
    return response.data;
  },
  adminGroupRoster: async (semesterId: string, signal?: AbortSignal): Promise<GroupRoster> =>
    (await api.get(`/admin/semesters/${semesterId}/groups`, { signal })).data,
  /** Programme scope. dry_run answers what would change and saves nothing. */
  adminPlaceInGroup: async (semesterId: string, studentId: string, classGroup: string, dryRun = false): Promise<GroupChange> => {
    const response = await api.put(`/admin/semesters/${semesterId}/groups/${studentId}`, { class_group: classGroup, dry_run: dryRun });
    if (!dryRun) clearApiCache();
    return response.data;
  },
  adminRemoveFromGroup: async (semesterId: string, studentId: string): Promise<{ removed: boolean; class_group: string }> => {
    const response = await api.delete(`/admin/semesters/${semesterId}/groups/${studentId}`);
    clearApiCache();
    return response.data;
  },
  /** Course scope: one enrolment to another group of that course. */
  moveCourseGroup: async (enrolmentId: string, classGroup: string, dryRun = false): Promise<GroupChange> => {
    const response = await api.put(`/enrolments/${enrolmentId}/group`, { class_group: classGroup, dry_run: dryRun });
    if (!dryRun) clearApiCache();
    return response.data;
  },

  // Admin backend CRUD endpoints
  adminGetStudents: async (skip?: number, limit?: number, search?: string): Promise<{ items: AdminStudent[]; total: number }> => {
    return cachedGet('/admin/students', { skip, limit, search });
  },
  adminCreateStudent: async (student: any): Promise<any> => {
    const response = await api.post('/admin/students', student);
    return response.data;
  },
  adminGetFaceRegistration: async (studentId: number | string, signal?: AbortSignal): Promise<FaceRegistration> => {
    return (await api.get(`/admin/students/${studentId}/face`, { signal, timeout: 15000 })).data;
  },
  adminGetStaffDetails: async (lecturerId: number | string, signal?: AbortSignal): Promise<StaffDetails> => {
    return (await api.get(`/admin/staff/${lecturerId}/details`, { signal, timeout: 15000 })).data;
  },
  adminGetStudentDetails: async (studentId: number | string, signal?: AbortSignal): Promise<StudentDetails> => {
    return (await api.get(`/admin/students/${studentId}/details`, { signal, timeout: 15000 })).data;
  },
  /** onProgress: the downloaded share (0–1), or null while the total size is unknown. */
  adminGetFacePhoto: async (studentId: number | string, registrationVersion: string, signal?: AbortSignal, onProgress?: (share: number | null) => void): Promise<Blob> => {
    try {
      return (await api.get(`/admin/students/${studentId}/face/photo`, { params: { registration_version: registrationVersion }, responseType: 'blob', signal, timeout: 15000,
        onDownloadProgress: onProgress && (event => onProgress(event.total ? Math.min(1, event.loaded / event.total) : null)) })).data;
    } catch (error) {
      // A failed blob request carries its JSON error body as a Blob; decode it so the dialog can show the server's own message.
      const response = (error as { response?: { data?: unknown } })?.response;
      if (response?.data instanceof Blob) { try { response.data = JSON.parse(await response.data.text()); } catch { /* keep the generic message */ } }
      throw error;
    }
  },
  adminResetFace: async (studentId: number | string, current_password: string, registration_version: string): Promise<FaceRegistration> => {
    return (await api.post(`/admin/students/${studentId}/face/reset`, { current_password, registration_version, confirm_reset: true }, { timeout: 15000 })).data;
  },
  adminUpdateStudent: async (studentId: number | string, student: any): Promise<any> => {
    const response = await api.put(`/admin/students/${studentId}`, student);
    return response.data;
  },
  adminDeleteStudent: async (studentId: number | string): Promise<any> => {
    const response = await api.delete(`/admin/students/${studentId}`);
    return response.data;
  },
  adminGetStaff: async (skip?: number, limit?: number, search?: string): Promise<{ items: AdminStaff[]; total: number }> => {
    return cachedGet('/admin/staff', { skip, limit, search });
  },
  adminCreateStaff: async (staff: any): Promise<any> => {
    const response = await api.post('/admin/staff', staff);
    return response.data;
  },
  adminUpdateStaff: async (lecturerId: number | string, staff: any): Promise<any> => {
    const response = await api.put(`/admin/staff/${lecturerId}`, staff);
    return response.data;
  },
  adminDeleteStaff: async (lecturerId: number | string): Promise<any> => {
    const response = await api.delete(`/admin/staff/${lecturerId}`);
    return response.data;
  },
  adminGetAnnouncements: async (): Promise<Announcement[]> => {
    return cachedGet('/admin/announcements');
  },
  adminCreateAnnouncement: async (announcement: any): Promise<Announcement> => {
    const response = await api.post('/admin/announcements', announcement);
    return response.data;
  },
  adminUpdateAnnouncement: async (announcementId: number | string, announcement: any): Promise<Announcement> => {
    const response = await api.put(`/admin/announcements/${announcementId}`, announcement);
    return response.data;
  },
  adminDeleteAnnouncement: async (announcementId: number | string): Promise<any> => {
    const response = await api.delete(`/admin/announcements/${announcementId}`);
    return response.data;
  },

  // Programmes CRUD
  getAcademicCalendar: async (): Promise<AcademicCalendar> => (await api.get('/academic-calendar', { timeout: 10000 })).data,
  adminGetSemesters: async (): Promise<AcademicSemester[]> => (await api.get('/admin/semesters')).data,
  adminPreviewRollover: async (body: { source_semester_id: string; target_semester_id: string; course_ids?: string[] }, signal?: AbortSignal): Promise<RolloverPreview> =>
    (await api.post('/admin/semesters/rollover-preview', body, { signal })).data,
  adminSaveSemester: async (body: SemesterWrite | (Omit<SemesterWrite, 'end_date'> & { semester_type: 'long' | 'short' }), id?: string): Promise<AcademicSemester> =>
    (await (id ? api.put(`/admin/semesters/${id}`, body) : api.post('/admin/semesters', body))).data,
  adminDeleteSemester: async (id: string): Promise<{ message: string; detached_courses: number }> =>
    (await api.delete(`/admin/semesters/${id}`)).data,
  adminGetProgrammes: async (): Promise<Programme[]> => {
    return cachedGet('/admin/programmes');
  },
  adminCreateProgramme: async (programme: Omit<Programme, 'id'>): Promise<Programme> => {
    const response = await api.post('/admin/programmes', programme);
    return response.data;
  },
  adminUpdateProgramme: async (programmeId: number | string, programme: Omit<Programme, 'id'>): Promise<Programme> => {
    const response = await api.put(`/admin/programmes/${programmeId}`, programme);
    return response.data;
  },
  adminDeleteProgramme: async (programmeId: number | string): Promise<any> => {
    const response = await api.delete(`/admin/programmes/${programmeId}`);
    return response.data;
  },

  // Courses CRUD
  adminGetCourses: async (): Promise<Course[]> => {
    return cachedGet('/admin/courses');
  },
  adminCreateCourse: async (course: Omit<Course, 'id'>): Promise<Course> => {
    const response = await api.post('/admin/courses', course);
    return response.data;
  },
  adminUpdateCourse: async (courseId: number | string, course: Omit<Course, 'id'>): Promise<Course> => {
    const response = await api.put(`/admin/courses/${courseId}`, course);
    return response.data;
  },
  adminDeleteCourse: async (courseId: number | string): Promise<any> => {
    const response = await api.delete(`/admin/courses/${courseId}`);
    return response.data;
  },

  // Course Staff Assignments CRUD
  adminGetAssignments: async (): Promise<CourseStaffAssignment[]> => {
    return cachedGet('/admin/assignments');
  },
  adminGetTimetable: async (semesterId: string, filter: TimetableScope, signal?: AbortSignal, onDate?: string): Promise<Course[]> =>
    (await api.get('/admin/timetable', { params: { semester_id: semesterId, programme_id: filter.programmeId, course_id: filter.courseId, on_date: onDate }, signal })).data,
  adminUpdateTimetableSlot: async (
    meetingId: number | string,
    slot: { day: string; start: string; end: string; room: string }
  ): Promise<any> => {
    const response = await api.put(`/admin/timetable/${meetingId}`, slot);
    clearApiCache();
    return response.data;
  },
  adminDeleteTimetableSlot: async (meetingId: number | string): Promise<any> => {
    const response = await api.delete(`/admin/timetable/${meetingId}`);
    clearApiCache();
    return response.data;
  },
  adminCreateAssignments: async (assignment: { course_id: string; lecturer_id: string; roles: string[] }): Promise<CourseStaffAssignment[]> => {
    const response = await api.post('/admin/assignments/batch', assignment);
    clearApiCache();   // the assignment list (cached) now has this role
    return response.data;
  },
  adminAssignmentImpact: async (courseId: string, lecturerId: string, roles: string[]): Promise<RoleImpact> => {
    const params = new URLSearchParams({ course_id: courseId, lecturer_id: lecturerId });
    roles.forEach(role => params.append('roles', role));
    return (await api.get(`/admin/assignments/impact?${params.toString()}`)).data;
  },
  /** Exactly these roles for one staff member in one course, saved together (any conflict changes nothing). [] removes the assignment. */
  adminSetAssignmentRoles: async (body: { course_id: string; lecturer_id: string; roles: string[] }): Promise<CourseStaffAssignment[]> => {
    const response = await api.put('/admin/assignments/roles', body);
    clearApiCache();
    return response.data;
  },
  adminDeleteAssignment: async (assignmentId: number | string): Promise<any> => {
    const response = await api.delete(`/admin/assignments/${assignmentId}`);
    clearApiCache();
    return response.data;
  },

  // Student Programme Assignment
  adminAssignStudentProgramme: async (studentId: number | string, programmeId: number | string | null): Promise<any> => {
    const response = await api.put(`/admin/students/${studentId}/programme`, { programme_id: programmeId });
    return response.data;
  },

  // Programme and first course saved together by the server in one transaction. Repeating the same call is safe (it answers "already saved").
  adminSaveStudentAllocation: async (allocation: { student_id: number | string; programme_id: number | string; course_id: number | string; semester?: string; class_group?: string }): Promise<{ message: string; programme_changed: boolean; enrolled: boolean }> => {
    try {
      return (await api.post('/admin/student-allocations', allocation)).data;
    } catch (error: any) {
      // No answer or a server failure: the save may still have been committed, so cached lists must not be reused.
      if (!error.response || error.response.status >= 500) clearApiCache();
      throw error;
    }
  },

  // Student Enrolments CRUD
  adminGetEnrolments: async (): Promise<Enrolment[]> => {
    return cachedGet('/admin/enrolments');
  },
  adminCreateEnrolment: async (enrolment: { student_id: number | string; course_id: number | string; semester?: string; class_group?: string }): Promise<any> => {
    const response = await api.post('/admin/enrolments', enrolment);
    return response.data;
  },
  adminDeleteEnrolment: async (enrolmentId: number | string): Promise<any> => {
    const response = await api.delete(`/admin/enrolments/${enrolmentId}`);
    return response.data;
  },

  // Admin Attendance APIs
  // Every admin attendance read and edit names the chosen programme and course; the server refuses any that do not belong together.
  adminGetSessions: async (filter: TimetableFilter, signal?: AbortSignal): Promise<AdminSession[]> =>
    (await api.get('/admin/sessions', { params: { programme_id: filter.programmeId, course_id: filter.courseId }, signal, timeout: 15000 })).data,
  adminGetSessionScope: async (sessionId: string, signal?: AbortSignal): Promise<{ programme_id: string; course_id: string; course_code: string; course_name: string }> =>
    (await api.get(`/admin/sessions/${encodeURIComponent(sessionId)}/scope`, { signal, timeout: 10000 })).data,
  adminGetSessionAttendance: async (sessionId: number | string, filter: TimetableFilter, signal?: AbortSignal): Promise<AdminSessionAttendanceResponse> => {
    const response = await api.get(`/admin/sessions/${encodeURIComponent(String(sessionId))}/attendance`, { params: { programme_id: filter.programmeId, course_id: filter.courseId }, signal });
    return response.data;
  },
  adminUpdateAttendance: async (sessionId: number | string, studentId: number | string, data: { status: 'present' | 'absent'; wifi_verified: boolean; liveness_passed: boolean }, filter: TimetableFilter): Promise<{ message: string; marked_at: string; method: string }> => {
    const response = await api.put(`/admin/attendance/${encodeURIComponent(String(sessionId))}/${encodeURIComponent(String(studentId))}`, data, { params: { programme_id: filter.programmeId, course_id: filter.courseId } });
    return response.data;
  },

  // Campus Network whitelist + security settings
  adminDetectCurrentConnection: async (): Promise<{
    client_ip: string;
    public_ip?: string | null;
    public_cidr?: string | null;
    local_ip?: string | null;
    local_cidr?: string | null;
    ipv6_address?: string;
    cidr: string;
    label: string;
    ssid?: string;
    bssid?: string;
    location?: string;
    user_agent: string;
    protocol: string;
  }> => {
    const response = await api.get('/admin/detect-connection');
    return response.data;
  },
  adminGetCampusNetworks: async (): Promise<CampusNetwork[]> => {
    return cachedGet('/admin/campus-networks');
  },
  adminCreateCampusNetwork: async (net: Omit<CampusNetwork, 'id'>): Promise<CampusNetwork> => {
    const response = await api.post('/admin/campus-networks', net);
    return response.data;
  },
  adminUpdateCampusNetwork: async (netId: number | string, net: Partial<Omit<CampusNetwork, 'id'>>): Promise<CampusNetwork> => {
    const response = await api.put(`/admin/campus-networks/${netId}`, net);
    return response.data;
  },
  adminDeleteCampusNetwork: async (netId: number | string): Promise<any> => {
    const response = await api.delete(`/admin/campus-networks/${encodeURIComponent(String(netId))}`);
    return response.data;
  },
  adminGetSecuritySettings: async (): Promise<SecuritySettings> => {
    return cachedGet('/admin/security-settings');
  },
  adminUpdateSecuritySettings: async (settings: SecuritySettings): Promise<SecuritySettings> => {
    const response = await api.put('/admin/security-settings', { settings });
    return response.data;
  },

  studentGetProfile: async (): Promise<StudentProfile> => {
    return cachedGet('/students/me/profile');
  },
  /** `scope: 'current'` is the dashboard's view (courses of a running semester only); the default keeps every retained enrolment for history and forms. */
  studentGetEnrolments: async (scope: 'all' | 'current' = 'all'): Promise<StudentEnrolmentDetail[]> => {
    return cachedGet('/students/me/enrolments', scope === 'current' ? { scope } : undefined);
  },
  studentGetMedicalLeave: async (signal?: AbortSignal): Promise<MedicalLeaveRecord[]> => {
    const response = await api.get('/students/me/medical-leave', { signal, timeout: 15000 });
    return response.data;
  },
  studentSubmitMedicalLeave: async (data: FormData, onProgress?: (percent: number) => void): Promise<MedicalLeaveRecord> => {
    const response = await api.post('/students/me/medical-leave', data, {
      headers: { 'Content-Type': undefined },
      onUploadProgress: event => {
        const ratio = event.progress ?? (event.total ? event.loaded / event.total : null);
        if (ratio !== null) onProgress?.(Math.min(100, Math.max(0, Math.round(ratio * 100))));
      },
    });
    return response.data;
  },
  studentDownloadMedicalProof: async (requestId: string): Promise<Blob> => {
    const response = await api.get(`/students/me/medical-leave/${encodeURIComponent(requestId)}/proof`, { responseType: 'blob' });
    return response.data;
  },
  studentGetCourses: async (semesterId: string, signal?: AbortSignal, onDate?: string): Promise<Course[]> =>
    (await api.get('/students/me/courses', { params: { semester_id: semesterId, on_date: onDate }, signal })).data,
  studentGetAttendance: async (): Promise<StudentAttendanceRecord[]> => {
    return cachedGet('/students/me/attendance');
  },
  /** `scope: 'current'` limits it to classes held in a running semester; the default is the full retained history. */
  studentGetAttendanceSessions: async (scope: 'all' | 'current' = 'all'): Promise<StudentAttendanceSession[]> => {
    return cachedGet('/students/me/attendance-sessions', scope === 'current' ? { scope } : undefined);
  },
  /** Never cached: a stale suggestion would send a student to a class that has closed. */
  studentGetNextAction: async (): Promise<StudentNextAction> => (await api.get('/students/me/next-action', { timeout: 15000 })).data,
  studentGetActiveSessions: async (): Promise<StudentActiveSession[]> => {
    return cachedGet('/students/me/active-sessions');
  },
  studentGetAnnouncements: async (): Promise<Announcement[]> => {
    return cachedGet('/students/me/announcements');
  },
  studentDownloadAnnouncementAttachment: async (announcementId: string | number, signal?: AbortSignal): Promise<Blob> => {
    const response = await api.get(`/students/me/announcements/${announcementId}/attachment`, { responseType: 'blob', signal });
    return response.data;
  },
  /** A notice this staff member can see (including ones they did not write). */
  lecturerDownloadAnnouncementAttachment: async (announcementId: string | number, signal?: AbortSignal): Promise<Blob> =>
    (await api.get(`/lecturers/me/announcements/${announcementId}/attachment`, { responseType: 'blob', signal })).data,
  /** The file on one of this lecturer's own course notices. */
  lecturerDownloadCourseAnnouncementAttachment: async (announcementId: string | number, signal?: AbortSignal): Promise<Blob> =>
    (await api.get(`/lecturers/me/course-announcements/${announcementId}/attachment`, { responseType: 'blob', signal })).data,
  adminDownloadAnnouncementAttachment: async (announcementId: string | number, signal?: AbortSignal): Promise<Blob> =>
    (await api.get(`/admin/announcements/${announcementId}/attachment`, { responseType: 'blob', signal })).data,
  lecturerGetAnnouncements: async (): Promise<Announcement[]> => {
    return cachedGet('/lecturers/me/announcements');
  },
  lecturerGetCourseAnnouncements: async (): Promise<Announcement[]> => {
    const response = await api.get('/lecturers/me/course-announcements');
    return response.data;
  },
  lecturerGetCourseAnnouncementOptions: async (): Promise<CourseAnnouncementOption[]> => {
    return cachedGet('/lecturers/me/course-announcement-options');
  },
  lecturerCreateCourseAnnouncement: async (data: FormData, onProgress?: (percent: number) => void): Promise<Announcement> => {
    const response = await api.post('/lecturers/me/course-announcements', data, {
      headers: { 'Content-Type': undefined },   // let the browser send multipart/form-data with its boundary (the instance default is JSON)
      onUploadProgress: event => {
        if (event.total) onProgress?.(Math.min(99, Math.round((event.loaded / event.total) * 100)));
      },
    });
    clearApiCache();
    return response.data;
  },
  lecturerUpdateCourseAnnouncement: async (id: string | number, data: FormData, onProgress?: (percent: number) => void): Promise<Announcement> => {
    const response = await api.put(`/lecturers/me/course-announcements/${id}`, data, {
      headers: { 'Content-Type': undefined },   // let the browser send multipart/form-data with its boundary (the instance default is JSON)
      onUploadProgress: event => {
        if (event.total) onProgress?.(Math.min(99, Math.round((event.loaded / event.total) * 100)));
      },
    });
    clearApiCache();
    return response.data;
  },
  lecturerDeleteCourseAnnouncement: async (id: string | number) => {
    const response = await api.delete(`/lecturers/me/course-announcements/${id}`);
    clearApiCache();
    return response.data;
  },

  // ─── User Profile & Account Settings APIs ──────────────────────────
  getUserProfile: async () => {
    return cachedGet('/auth/me');
  },
  // Public and sent without the session token, to the same server the rest of the app uses. A non-2xx answer rejects, so callers keep the bundled logo.
  changePassword: async (data: { current_password: string; new_password: string }) => {
    const response = await api.put('/auth/me/change-password', data);
    return response.data;
  },
  updateUserSettings: async (settings: Record<string, any>, options?: { timeout: number }) => {
    const response = await api.put('/auth/me/settings', settings, options);
    return response.data;
  },
  updateUserAvatar: async (avatarUrl: string) => {
    const response = await api.put('/auth/me/avatar', { avatar_url: avatarUrl });
    return response.data;
  },
  uploadUserAvatar: async (file: Blob): Promise<{ avatar_url: string }> => {
    const form = new FormData();
    form.append('file', file, 'avatar');
    return (await api.post('/auth/me/avatar/upload', form, { headers: { 'Content-Type': undefined } })).data;
  },
  updateAdminProfile: async (data: { name: string; email: string; code: string }) => {
    const response = await api.put('/auth/me/admin-profile', data);
    return response.data;
  },
  fetchSystemLanguages: async () => {
    return cachedGet('/api/v1/system/languages');
  },

  // Admin Reports & Audit Logs API
  studentGetFeedback: async (signal?: AbortSignal): Promise<StudentFeedbackReport[]> => (await api.get('/students/me/feedback', { signal, timeout: 15000 })).data,
  studentCreateFeedback: async (data: FormData): Promise<StudentFeedbackReport> =>
    (await api.post('/students/me/feedback', data, { headers: { 'Content-Type': undefined } })).data,
  downloadFeedbackAttachment: async (id: string, admin = false, signal?: AbortSignal): Promise<Blob> =>
    (await api.get(`${admin ? '/admin/reports' : '/students/me'}/feedback/${encodeURIComponent(id)}/attachment`, { responseType: 'blob', signal })).data,
  getAdminFeedback: async (status?: string, category?: string, signal?: AbortSignal) => {
    const params = new URLSearchParams();
    if (status && status !== 'All') params.append('status', status);
    if (category && category !== 'All') params.append('category', category);
    const response = await api.get<StudentFeedbackReport[]>(`/admin/reports/feedback?${params.toString()}`, { signal, timeout: 15000 });
    return response.data;
  },
  updateAdminFeedback: async (feedbackId: string, data: { status: string; priority?: FeedbackSeverity; expected_status?: string; admin_notes?: string; student_response?: string }) => {
    const response = await api.put<StudentFeedbackReport>(`/admin/reports/feedback/${feedbackId}`, data);
    return response.data;
  },
  getAdminMCReports: async (status?: string, signal?: AbortSignal) => {
    const params = new URLSearchParams();
    if (status && status !== 'All') params.append('status', status);
    const response = await api.get<MCReportItem[]>(`/admin/reports/mc?${params.toString()}`, { signal, timeout: 15000 });
    return response.data;
  },
  getAdminMCProof: async (requestId: string): Promise<Blob> => {
    const response = await api.get(`/admin/reports/mc/${encodeURIComponent(requestId)}/proof`, { responseType: 'blob' });
    return response.data;
  },
  updateAdminMCReport: async (recordId: string, status: string, source: MCReportItem['source'] = 'attendance', reviewerNote = '') => {
    const response = await api.put(`/admin/reports/mc/${recordId}`, { status, source, reviewer_note: reviewerNote });
    return response.data;
  },
  /** `range` bounds are timezone-aware instants: created_from inclusive, created_to EXCLUSIVE. */
  getAdminAuditLogs: async (category?: string, search?: string, range?: { created_from?: string; created_to?: string }, signal?: AbortSignal) => {
    const params = new URLSearchParams();
    if (category && category.toLowerCase() !== 'all') params.append('category', category);
    if (search) params.append('search', search);
    if (range?.created_from) params.append('created_from', range.created_from);
    if (range?.created_to) params.append('created_to', range.created_to);
    const response = await api.get<AuditLogEntry[]>(`/admin/audit/logs?${params.toString()}`, { signal });
    return response.data;
  },
  getAuditIPLocation: async (ipAddress: string) => {
    const response = await api.get<AuditIPLocation>('/admin/audit/ip-location', {
      params: { ip: ipAddress },
    });
    return response.data;
  },
  getAuditMapConfig: async () => {
    const response = await api.get<{ api_key: string }>('/admin/audit/map-config');
    return response.data;
  },
  createAdminAuditLog: async (data: { category: string; action: string; details?: string; ip_address?: string }) => {
    const response = await api.post<AuditLogEntry>('/admin/audit/logs', data);
    return response.data;
  },
};

export type FeedbackSeverity = 'Low' | 'Medium' | 'High' | 'Urgent';
export interface StudentFeedbackReport {
  /** The administrator's severity; null until a report is reviewed, and never sent to the student who wrote it. */
  priority?: FeedbackSeverity | null;
  priority_set_at?: string | null;
  attachment_name?: string | null;
  attachment_type?: string | null;
  id: string;
  student_id?: string;
  student_name: string;
  student_code: string;
  subject: string;
  category: string;
  message: string;
  status: string;
  admin_notes?: string;
  student_response?: string | null;
  created_at: string;
}

export interface MCReportItem {
  id: string;
  source?: 'request' | 'attendance';
  start_date?: string | null;
  end_date?: string | null;
  reason?: string | null;
  file_name?: string | null;
  file_type?: string | null;
  student_id: string;
  student_name: string;
  student_code: string;
  course_name: string;
  course_code: string;
  mc_proof_url?: string;
  timestamp: string;
  status: string;
  flag_reason?: string;
}

export interface AuditLogEntry {
  id: string;
  user_id?: string;
  user_name: string;
  user_role: string;
  category: string; // 'admin' | 'staff'
  action: string;
  details?: string;
  ip_address?: string;
  created_at: string;
}

export interface AuditIPLocation {
  available: boolean;
  latitude?: number;
  longitude?: number;
  city?: string;
  region?: string;
  country?: string;
  resolved_ip?: string;
  network?: string;
  is_approximate: boolean;
  source_kind: 'public' | 'local_egress' | 'local' | 'invalid';
  message?: string;
}
