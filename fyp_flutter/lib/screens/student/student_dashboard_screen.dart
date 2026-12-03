import '../../widgets/check_in_success_dialog.dart';
import '../../widgets/network_error_banner.dart';
// ignore_for_file: deprecated_member_use, use_build_context_synchronously
import '../../i18n/tr.dart';
import '../../widgets/brand_refresh.dart';
import 'dart:async';
import 'dart:convert';
import 'package:flutter/material.dart';
import 'package:google_fonts/google_fonts.dart';
import 'package:http/http.dart' as http;
import 'package:shared_preferences/shared_preferences.dart';
import '../../main.dart'; // for ApiConfig
import '../../widgets/glass_card.dart';
import '../../widgets/attendance_guidance.dart';
import '../../widgets/course_notices.dart';
import '../../widgets/shimmer_loading.dart';
import 'face_scanner_screen.dart';
import 'full_timetable_screen.dart';
import 'overall_attendance_screen.dart';
import '../system/profile_screen.dart';
import '../system/notifications_screen.dart';
import '../../services/live_updates.dart';
import '../../services/class_checkin.dart';
import '../../services/academic_calendar.dart';
import '../../services/attendance_parity.dart';
import '../../services/local_cache_service.dart';
import '../../services/mobile_push.dart';

String? _toastSessionToken;
final Set<String> _toastedNoticeIds = {};

/// Notices already popped up during this sign-in. Kept outside the dashboard, which is rebuilt on every
/// Home / Student / Staff switch; a different token (a new sign-in) starts with an empty list.
@visibleForTesting
Set<String> toastedNoticesFor(String token) {
  if (_toastSessionToken != token) {
    _toastSessionToken = token;
    _toastedNoticeIds.clear();
  }
  return _toastedNoticeIds;
}

// -----------------------------------------------------------------
// SCREEN 2: Student Main Dashboard Shell (Tab Layout)
// -----------------------------------------------------------------
class MainScreen extends StatefulWidget {
  final dynamic studentId;
  final String studentName;
  final String studentCode;
  final String studentEmail;
  final String authToken;
  final bool isFaceRegistered;
  final bool isCheckedInToday;
  final List<Map<String, dynamic>> attendanceHistory;
  final List<Map<String, dynamic>> studentSchedule;
  final List<Map<String, dynamic>> announcements;
  final bool isDatabaseOffline;
  final bool isSyncing;

  final VoidCallback onLogout;
  final Future<void> Function() onSyncRequested;
  final Future<void> Function()? onAttendanceRefresh;
  final Future<void> Function()? onAnnouncementsRefresh;
  final Future<List<Map<String, dynamic>>> Function() onTimetableRefresh;
  final Future<List<Map<String, dynamic>>> Function(DateTime)? onTimetableWeek;
  final Function(
    dynamic,
    String,
    String,
    String,
    bool, {
    int? challengeMs,
    Map<String, dynamic>? extraDetails,
  })
  onCheckInComplete;
  final VoidCallback onRegisterFace;
  final Future<void> Function()? onFaceStatusRefresh;

  const MainScreen({
    super.key,
    required this.studentId,
    required this.studentName,
    required this.studentCode,
    required this.studentEmail,
    required this.authToken,
    required this.isFaceRegistered,
    required this.isCheckedInToday,
    required this.attendanceHistory,
    required this.studentSchedule,
    required this.announcements,
    required this.isDatabaseOffline,
    required this.isSyncing,
    required this.onLogout,
    required this.onSyncRequested,
    this.onAttendanceRefresh,
    this.onAnnouncementsRefresh,
    required this.onTimetableRefresh,
    this.onTimetableWeek,
    required this.onCheckInComplete,
    required this.onRegisterFace,
    this.onFaceStatusRefresh,
  });

  @override
  State<MainScreen> createState() => _MainScreenState();
}

class _MainScreenState extends State<MainScreen> with WidgetsBindingObserver {
  int _activeTabIndex = 0; // 0 for Check-In, 1 for Schedule, 2 for History
  late PageController _pageController;

  // Real active sessions queried from backend
  List<Map<String, dynamic>> activeSessions = [];
  bool isLoadingSessions = false;
  bool _hasLoadedSessions = false;
  String? sessionsError;
  // The server could not be reached on the last try, so what is on screen is the saved copy (the banner says so).
  bool _sessionsFailed = false, _refreshFailed = false, _retryingNetwork = false;

  // Report state variables
  int _attendanceFilterIndex = 0; // 0 for Today, 1 for Overall

  Timer? _refreshTimer;
  bool _refreshInProgress = false;
  LiveUpdates? _live;
  DateTime _lastRefresh = DateTime.now();
  final Set<String> _pendingTopics = {};
  Set<String> get _shownNotificationIds => toastedNoticesFor(widget.authToken);
  List<Map<String, dynamic>> _notifications = [];
  // The first list after opening or returning to the app is only remembered: the push already showed what came while
  // the app was closed, and older unread notices stay in the bell list. Notices that arrive after that pop up.
  bool _alertBaseline = true;

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed) _alertBaseline = true;
  }

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _pageController = PageController(initialPage: _activeTabIndex);
    fetchActiveSessions(showInitialLoading: true);
    unawaited(_fetchLiveNotifications());
    _startLive();
    _refreshTimer = Timer.periodic(const Duration(seconds: 10), (_) {
      if (_live?.foreground != false && (_live?.connected != true || DateTime.now().difference(_lastRefresh).inSeconds >= 60)) {
        unawaited(_refreshDashboardData());
      }
    });
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _refreshTimer?.cancel();
    _live?.dispose();
    _pageController.dispose();
    super.dispose();
  }

  String _monthAbbreviation(int month) {
    const months = [
      'Jan',
      'Feb',
      'Mar',
      'Apr',
      'May',
      'Jun',
      'Jul',
      'Aug',
      'Sep',
      'Oct',
      'Nov',
      'Dec',
    ];
    return months[month - 1];
  }

  String _monthFullName(int month) {
    const months = [
      'January',
      'February',
      'March',
      'April',
      'May',
      'June',
      'July',
      'August',
      'September',
      'October',
      'November',
      'December',
    ];
    return months[month - 1];
  }

  String _dayOfWeekName(int day) {
    const days = [
      'Monday',
      'Tuesday',
      'Wednesday',
      'Thursday',
      'Friday',
      'Saturday',
      'Sunday',
    ];
    return days[day - 1];
  }

  int getMarkedCountForDate(DateTime date) {
    return widget.attendanceHistory.where((log) {
      final isVerified = log['status'].toString().toLowerCase() == 'verified';
      return isVerified && attendanceOnDate(log, date);
    }).length;
  }

  List<Map<String, dynamic>> getClassesForDate(DateTime date) {
    final dayName = _dayOfWeekName(date.weekday);
    final unique = <String, Map<String, dynamic>>{};
    for (final item in widget.studentSchedule.where(
      (meeting) => meeting['day'] == dayName && (SemesterWindow.parse(meeting['semester'])?.contains(date) ?? true),
    )) {
      final key =
          item['meetingId']?.toString() ??
          '${item['courseCode']}|${item['classGroup']}|${item['group']}|${item['startTime']}';
      unique[key] = item;
    }
    final classes = unique.values.toList();
    classes.sort(
      (a, b) => a['startTime'].toString().compareTo(b['startTime'].toString()),
    );
    return classes;
  }

  String getTodayCheckInTime() {
    final todayLog = widget.attendanceHistory.firstWhere((log) {
      final isVerified = log['status'].toString().toLowerCase() == 'verified';
      return attendanceOnDate(log, ApiConfig.now) && isVerified;
    }, orElse: () => <String, dynamic>{});
    if (todayLog.isEmpty) return "-";
    return attendanceTimeLabel(attendanceCampusTime(todayLog)!);
  }

  // Parse a "HH:mm" (24h) timetable string into a DateTime anchored to today.
  DateTime? _parseTodayTime(String? hhmm) {
    if (hhmm == null || !hhmm.contains(':')) return null;
    final parts = hhmm.split(':');
    final h = int.tryParse(parts[0]);
    final m = int.tryParse(parts[1]);
    if (h == null || m == null) return null;
    final now = ApiConfig.now;
    // ApiConfig.now represents campus wall time with a UTC flag; keep the
    // same representation instead of applying the phone timezone a second time.
    return DateTime.utc(now.year, now.month, now.day, h, m);
  }

  // Format a "HH:mm" timetable string into a 12h display label e.g. "02:00 PM".
  String _formatDisplayTime(String? hhmm) {
    final dt = _parseTodayTime(hhmm);
    if (dt == null) return "-";
    final hour = dt.hour == 0 ? 12 : (dt.hour > 12 ? dt.hour - 12 : dt.hour);
    final amPm = dt.hour >= 12 ? 'PM' : 'AM';
    return "${hour.toString().padLeft(2, '0')}:${dt.minute.toString().padLeft(2, '0')} $amPm";
  }

  // Pick today's relevant class from the timetable: the one running now,
  // else the next upcoming today, else the last finished one. Null = no class.
  Map<String, dynamic>? getTodaySessionWindow() {
    final now = ApiConfig.now;
    final todays = getClassesForDate(now);
    if (todays.isEmpty) return null;

    Map<String, dynamic>? active;
    Map<String, dynamic>? upcoming;
    Map<String, dynamic>? finished;
    for (final s in todays) {
      final start = _parseTodayTime(s['startTime']);
      final end = _parseTodayTime(s['endTime']);
      if (start == null || end == null) continue;
      if (!now.isBefore(start) && now.isBefore(end)) {
        active = s;
      } else if (now.isBefore(start)) {
        upcoming ??= s;
      } else {
        finished = s;
      }
    }
    return active ?? upcoming ?? finished;
  }

  // Returns 'none' | 'before' | 'active' | 'after' for the given class window.
  String windowStatus(Map<String, dynamic>? window) {
    if (window == null) return 'none';
    final now = ApiConfig.now;
    final start = _parseTodayTime(window['startTime']);
    final end = _parseTodayTime(window['endTime']);
    if (start == null || end == null) return 'none';
    if (now.isBefore(start)) return 'before';
    if (now.isBefore(end)) return 'active';
    return 'after';
  }

  // Shared authed GET helper — every read goes through the backend with JWT.
  Future<http.Response> _authedGet(String path) {
    final apiUrl = ApiConfig.getEffectiveUrl();
    return http
        .get(
          Uri.parse('$apiUrl$path'),
          headers: {
            'Content-Type': 'application/json',
            if (widget.authToken.isNotEmpty)
              'Authorization': 'Bearer ${widget.authToken}',
          },
        )
        .timeout(const Duration(seconds: 12));
  }

  void _startLive() {
    _live?.dispose();
    _live = LiveUpdates(baseUrl: ApiConfig.getEffectiveUrl(), token: widget.authToken,
        onTopics: (topics) => _refreshDashboardData(topics: topics));
  }

  @override
  void didUpdateWidget(covariant MainScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.authToken != widget.authToken || oldWidget.studentEmail != widget.studentEmail) {
      activeSessions = [];
      _notifications = [];
      _hasLoadedSessions = false;
      isLoadingSessions = false;
      sessionsError = null;
      _alertBaseline = true;   // another account: its existing notices are remembered, not popped up
      _startLive();
      unawaited(fetchActiveSessions(showInitialLoading: true));
      unawaited(_fetchLiveNotifications());
    }
  }

  Future<void> _refreshDashboardData({Set<String>? topics}) async {
    _pendingTopics.addAll(topics ?? {'timetable', 'sessions', 'attendance', 'notifications', 'account'});
    if (!mounted || _refreshInProgress) return;
    _refreshInProgress = true;
    try {
      while (mounted && _pendingTopics.isNotEmpty) {
        final changed = Set<String>.from(_pendingTopics);
        _pendingTopics.clear();
        if (changed.containsAll({'timetable', 'sessions', 'attendance'})) _lastRefresh = DateTime.now();
        await Future.wait([
          if (changed.contains('account') && widget.onFaceStatusRefresh != null) widget.onFaceStatusRefresh!(),
          if (changed.contains('timetable')) widget.onTimetableRefresh(),
          if (changed.contains('sessions') || changed.contains('attendance')) fetchActiveSessions(),
          if (changed.contains('attendance') && widget.onAttendanceRefresh != null) widget.onAttendanceRefresh!(),
          if (changed.contains('notifications') || changed.contains('notices')) _fetchLiveNotifications(),
          if (changed.contains('notices') && widget.onAnnouncementsRefresh != null) widget.onAnnouncementsRefresh!(),
        ]);
        // A full refresh loaded everything again, so the "Showing cached view" banner is no longer true.
        if (mounted && _refreshFailed && changed.containsAll({'timetable', 'sessions', 'attendance'})) setState(() => _refreshFailed = false);
      }
    } catch (e) {
      // Keep what is on screen and say it is the saved copy; the next refresh tries again.
      if (mounted) setState(() => _refreshFailed = true);
      debugPrint('Background refresh failed: $e');
    } finally {
      _refreshInProgress = false;
    }
  }

  Future<void> _retryConnection() async {
    if (_retryingNetwork) return;
    setState(() => _retryingNetwork = true);
    try {
      await Future.wait([widget.onSyncRequested(), fetchActiveSessions()]);
      if (mounted && !_sessionsFailed) setState(() => _refreshFailed = false);
    } catch (_) {
      // The banner stays; its Retry is still there.
    } finally {
      if (mounted) setState(() => _retryingNetwork = false);
    }
  }

  // Query active lectures matching this student's enrolments (backend API).
  Future<void> fetchActiveSessions({bool showInitialLoading = false}) async {
    if (isLoadingSessions) return;
    final token = widget.authToken, server = ApiConfig.getEffectiveUrl();
    final owner = widget.studentEmail.trim().toLowerCase();
    final cacheKey = LocalCacheService.cacheKey('cached_active_sessions', owner, server);
    bool current() => mounted && token == widget.authToken &&
        owner == widget.studentEmail.trim().toLowerCase() && server == ApiConfig.getEffectiveUrl();

    // Read the cache once during initial entry, never during background polling.
    if (!_hasLoadedSessions) {
      try {
        final prefs = await SharedPreferences.getInstance();
        final cachedSessionsStr = prefs.getString(cacheKey);
        if (cachedSessionsStr != null && cachedSessionsStr.isNotEmpty) {
          final List<dynamic> decoded = jsonDecode(cachedSessionsStr);
          final List<Map<String, dynamic>> mapped = decoded
              .map((e) => Map<String, dynamic>.from(e as Map))
              .toList();
          if (current()) {
            setState(() {
              activeSessions = mapped;
              _hasLoadedSessions = true;
              sessionsError = null;
            });
          }
        }
      } catch (_) {}
    }

    // Only the first screen load may show a skeleton. An empty list is a valid,
    // fully-loaded result and background polling must remain visually silent.
    if (showInitialLoading && !_hasLoadedSessions && activeSessions.isEmpty && mounted) {
      setState(() {
        isLoadingSessions = true;
        sessionsError = null;
      });
    }

    try {
      final response = await _authedGet('/students/me/active-sessions');
      if (!current()) return;
      if (response.statusCode != 200) {
        throw Exception('Could not load sessions (${response.statusCode}).');
      }
      final List<dynamic> rawList = jsonDecode(response.body) as List<dynamic>;
      final List<Map<String, dynamic>> loadedList = [];
      for (final item in rawList) {
        loadedList.add({
          'sessionId': item['id'],
          'courseCode': item['course_code'] ?? 'Unknown',
          'courseName': item['course_name'] ?? 'Unknown',
          'classGroup': item['class_group'] ?? 'All',
          'isOpen': item['is_open'] ?? true,
          'alreadyCheckedIn': item['already_checked_in'] ?? false,
          // The exact class: its timetable meeting (null for a replacement) and what the student may do now
          // ('eligible' | 'waiting' | 'checked_in'; null from an older server).
          'meetingId': item['meeting_id'],
          'checkinState': item['checkin_state'],
          'isReplacement': item['is_replacement'] ?? false,
          'scheduledStart': item['scheduled_start'],
          'scheduledEnd': item['scheduled_end'],
          'room': item['room'],
        });
      }

      if (current()) {
        final hasChanged = jsonEncode(activeSessions) != jsonEncode(loadedList);
        if (hasChanged || !_hasLoadedSessions || sessionsError != null || _sessionsFailed) {
          setState(() {
            activeSessions = loadedList;
            _hasLoadedSessions = true;
            sessionsError = null;
            _sessionsFailed = false;
          });
        } else {
          _hasLoadedSessions = true;
        }
      }

      // Save to cache
      final prefs = await SharedPreferences.getInstance();
      if (!current()) return;
      await prefs.setString(cacheKey, jsonEncode(loadedList));
    } catch (e) {
      debugPrint("Error loading active sessions: $e");

      // Only set error and show the Cloud Off block if we have absolutely no cached data
      if (!_hasLoadedSessions && activeSessions.isEmpty && current()) {
        setState(() => sessionsError = _friendlyError(e));
      } else if (current() && !_sessionsFailed) {
        setState(() => _sessionsFailed = true);   // the saved list stays, under the network banner
      }
    } finally {
      if (current() && isLoadingSessions) {
        setState(() => isLoadingSessions = false);
      }
    }
  }

  String _friendlyError(Object e) {
    final msg = e.toString().replaceAll("Exception: ", "");
    if (e is TimeoutException) {
      return "Server timed out. Check your connection and that the backend is running.";
    }
    if (msg.contains("SocketException") || msg.contains("Connection")) {
      return "Cannot reach the server. Make sure the backend is running.";
    }
    return msg;
  }

  Widget _buildFaceVerificationNotice() {
    if (widget.isFaceRegistered) return const SizedBox.shrink();
    return Container(
      margin: const EdgeInsets.only(bottom: 16),
      child: GlassCard(
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Row(
              children: [
                const Icon(
                  Icons.warning_amber_rounded,
                  color: Color(0xFFF59E0B),
                  size: 20,
                ),
                const SizedBox(width: 8),
                Text(
                  tr('Face Registration Required'),
                  style: GoogleFonts.spaceGrotesk(
                    fontSize: 13.5,
                    fontWeight: FontWeight.bold,
                    color: const Color(0xFF1E293B),
                  ),
                ),
              ],
            ),
            const SizedBox(height: 8),
            Text(
              tr('Register your live face before checking in. Once saved, only the administration office can reset it.'),
              style: GoogleFonts.inter(
                fontSize: 11,
                color: const Color(0xFF64748B),
              ),
            ),
            const SizedBox(height: 14),
            ElevatedButton.icon(
              onPressed: widget.onRegisterFace,
              icon: const Icon(Icons.face_retouching_natural, size: 14),
              label: Text(tr('Register face')),
              style: ElevatedButton.styleFrom(
                backgroundColor: const Color(0xFF2563EB),
                foregroundColor: Colors.white,
                padding: const EdgeInsets.symmetric(vertical: 14),
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(12),
                ),
                elevation: 1,
                textStyle: GoogleFonts.inter(
                  fontSize: 12,
                  fontWeight: FontWeight.bold,
                ),
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildTodayTimetableSection() {
    final todayName = _dayOfWeekName(ApiConfig.now.weekday);
    final todayClasses = widget.studentSchedule.where((item) {
      return item['day'].toString().toLowerCase() == todayName.toLowerCase();
    }).toList();

    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        InkWell(
          onTap: () {
            Navigator.push(
              context,
              MaterialPageRoute(
                builder: (context) => FullTimetableScreen(
                  schedule: widget.studentSchedule,
                  onRefresh: widget.onTimetableRefresh,
                  onWeek: widget.onTimetableWeek,
                ),
              ),
            );
          },
          borderRadius: BorderRadius.circular(8),
          child: Padding(
            padding: const EdgeInsets.symmetric(vertical: 4.0),
            child: Row(
              mainAxisAlignment: MainAxisAlignment.spaceBetween,
              children: [
                Text(
                  tr('Timetable'),
                  style: GoogleFonts.spaceGrotesk(
                    fontSize: 14,
                    fontWeight: FontWeight.bold,
                    color: Theme.of(context).brightness == Brightness.dark
                        ? Colors.white
                        : const Color(0xFF0F172A),
                  ),
                ),
                const Icon(
                  Icons.chevron_right,
                  color: Color(0xFF64748B),
                  size: 20,
                ),
              ],
            ),
          ),
        ),
        const SizedBox(height: 8),
        if (todayClasses.isEmpty)
          GlassCard(
            child: Padding(
              padding: const EdgeInsets.symmetric(vertical: 16.0),
              child: Center(
                child: Column(
                  children: [
                    const Icon(
                      Icons.event_busy_outlined,
                      color: Color(0xFF94A3B8),
                      size: 20,
                    ),
                    const SizedBox(height: 6),
                    Text(
                      tr('No classes scheduled for today.'),
                      style: GoogleFonts.inter(
                        fontSize: 11,
                        color: const Color(0xFF64748B),
                      ),
                    ),
                  ],
                ),
              ),
            ),
          )
        else
          ListView.separated(
            shrinkWrap: true,
            physics: const NeverScrollableScrollPhysics(),
            itemCount: todayClasses.length,
            separatorBuilder: (context, index) => const SizedBox(height: 10),
            itemBuilder: (context, index) {
              final item = todayClasses[index];
              final group = item['group'] ?? 'Lecture';
              final groupStr = group.toString().toLowerCase();
              final isLecture = groupStr.startsWith('l');
              final isTutor = groupStr.startsWith('t');
              final badgeLetter = isLecture ? 'L' : (isTutor ? 'T' : 'P');

              final Color themeColor = isLecture
                  ? const Color(0xFF2563EB)
                  : (isTutor
                        ? const Color(0xFF10B981)
                        : const Color(0xFFF59E0B));

              return GlassCard(
                padding: const EdgeInsets.symmetric(
                  horizontal: 14,
                  vertical: 12,
                ),
                child: Row(
                  children: [
                    CircleAvatar(
                      radius: 14,
                      backgroundColor: themeColor.withOpacity(0.15),
                      child: Text(
                        tr(badgeLetter),
                        style: GoogleFonts.spaceGrotesk(
                          fontSize: 11,
                          fontWeight: FontWeight.bold,
                          color: themeColor,
                        ),
                      ),
                    ),
                    const SizedBox(width: 12),
                    Expanded(
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Text(
                            tr('{v} - {v2} · Room {v3}', {'v': item['startTime'], 'v2': item['endTime'], 'v3': item['room']}),
                            style: GoogleFonts.inter(
                              fontSize: 9.5,
                              fontWeight: FontWeight.bold,
                              color: themeColor,
                            ),
                          ),
                          const SizedBox(height: 3),
                          Text(
                            "${item['courseName']} (${item['courseCode']})",
                            style: GoogleFonts.spaceGrotesk(
                              fontSize: 11,
                              fontWeight: FontWeight.bold,
                              color:
                                  Theme.of(context).brightness ==
                                      Brightness.dark
                                  ? Colors.white
                                  : const Color(0xFF0F172A),
                            ),
                          ),
                        ],
                      ),
                    ),
                  ],
                ),
              );
            },
          ),
      ],
    );
  }

  @override
  Widget build(BuildContext context) {
    final isDarkMode = Theme.of(context).brightness == Brightness.dark;
    final primaryTextColor = isDarkMode
        ? Colors.white
        : const Color(0xFF0F172A);
    final secondaryTextColor = isDarkMode
        ? const Color(0xFFA0A0A0)
        : const Color(0xFF64748B);
    final pillBgColor = isDarkMode
        ? const Color(0xFF181818)
        : const Color(0xFFF1F5F9);
    final borderColor = isDarkMode
        ? const Color(0xFF333333)
        : const Color(0xFFE2E8F0);

    return SafeArea(
      child: Column(
        children: [
          // Top Navigation Bar
          Padding(
            padding: const EdgeInsets.symmetric(
              horizontal: 16.0,
              vertical: 8.0,
            ),
            child: Row(
              mainAxisAlignment: MainAxisAlignment.spaceBetween,
              children: [
                Row(
                  children: [
                    Container(
                      height: 36,
                      width: 36,
                      decoration: BoxDecoration(
                        gradient: const LinearGradient(
                          colors: [Color(0xFF2563EB), Color(0xFF3B82F6)],
                        ),
                        borderRadius: BorderRadius.circular(10),
                      ),
                      child: const Center(
                        child: Icon(
                          Icons.qr_code_scanner,
                          color: Colors.white,
                          size: 18,
                        ),
                      ),
                    ),
                    const SizedBox(width: 10),
                    Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Row(
                          children: [
                            Text(
                              "${ApiConfig.now.day.toString().padLeft(2, '0')}-${ApiConfig.now.month.toString().padLeft(2, '0')}",
                              style: GoogleFonts.spaceGrotesk(
                                fontSize: 16,
                                fontWeight: FontWeight.w800,
                                color: primaryTextColor,
                                letterSpacing: -0.5,
                              ),
                            ),
                            const SizedBox(width: 5),
                            Text(
                              tr(_dayOfWeekName(ApiConfig.now.weekday)),
                              style: GoogleFonts.inter(
                                fontSize: 10,
                                fontWeight: FontWeight.w700,
                                color: secondaryTextColor,
                                letterSpacing: 0.5,
                              ),
                            ),
                          ],
                        ),
                        const SizedBox(height: 2),
                        Text(
                          tr('Smart Attendance Portal Client'),
                          style: GoogleFonts.inter(
                            fontSize: 8,
                            fontWeight: FontWeight.w600,
                            color: secondaryTextColor,
                            letterSpacing: 0.5,
                          ),
                        ),
                      ],
                    ),
                  ],
                ),

                Row(
                  children: [
                    IconButton(
                      onPressed: () {
                        Navigator.push(
                          context,
                          MaterialPageRoute(
                            builder: (_) => ProfileScreen(
                              authToken: widget.authToken,
                              apiBaseUrl: ApiConfig.getEffectiveUrl(),
                            ),
                          ),
                        );
                      },
                      icon: const Icon(
                        Icons.person_rounded,
                        color: Color(0xFF2563EB),
                        size: 18,
                      ),
                      style: IconButton.styleFrom(
                        backgroundColor: const Color(0xFFEFF6FF),
                        padding: const EdgeInsets.all(8),
                        shape: RoundedRectangleBorder(
                          borderRadius: BorderRadius.circular(10),
                        ),
                      ),
                    ),
                    const SizedBox(width: 8),
                    Stack(
                      clipBehavior: Clip.none,
                      children: [
                        IconButton(
                          tooltip: tr('Notifications'),
                          onPressed: _openNotificationsScreen,
                          icon: const Icon(
                            Icons.notifications_none_rounded,
                            color: Color(0xFF2563EB),
                            size: 18,
                          ),
                          style: IconButton.styleFrom(
                            backgroundColor: const Color(0xFFEFF6FF),
                            padding: const EdgeInsets.all(8),
                            shape: RoundedRectangleBorder(
                              borderRadius: BorderRadius.circular(10),
                            ),
                          ),
                        ),
                        if (_notifications.any((item) => item['is_read'] != true))
                          Positioned(
                            right: 4,
                            top: 4,
                            child: Container(
                              width: 8,
                              height: 8,
                              decoration: BoxDecoration(
                                color: const Color(0xFFEF4444),
                                shape: BoxShape.circle,
                                border: Border.all(color: Colors.white, width: 1.5),
                              ),
                            ),
                          ),
                      ],
                    ),
                    const SizedBox(width: 8),
                    IconButton(
                      onPressed: widget.onLogout,
                      icon: const Icon(
                        Icons.logout,
                        color: Color(0xFFEF4444),
                        size: 18,
                      ),
                      style: IconButton.styleFrom(
                        backgroundColor: const Color(0xFFFEF2F2),
                        padding: const EdgeInsets.all(8),
                        shape: RoundedRectangleBorder(
                          borderRadius: BorderRadius.circular(10),
                        ),
                      ),
                    ),
                  ],
                ),
              ],
            ),
          ),

          // Welcome Card (Positioned directly under the Appbar)
          Padding(
            padding: const EdgeInsets.symmetric(
              horizontal: 16.0,
              vertical: 6.0,
            ),
            child: GlassCard(
              child: Row(
                children: [
                  CircleAvatar(
                    radius: 24,
                    backgroundColor: const Color(
                      0xFF2563EB,
                    ).withValues(alpha: 0.1),
                    child: Text(
                      tr(widget.studentName
                          .substring(0, min(2, widget.studentName.length))
                          .toUpperCase()),
                      style: GoogleFonts.spaceGrotesk(
                        fontSize: 14,
                        fontWeight: FontWeight.bold,
                        color: const Color(0xFF2563EB),
                      ),
                    ),
                  ),
                  const SizedBox(width: 14),
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          tr('Welcome, {studentName}', {'studentName': widget.studentName}),
                          style: GoogleFonts.spaceGrotesk(
                            fontSize: 16,
                            fontWeight: FontWeight.bold,
                            color: primaryTextColor,
                          ),
                        ),
                        const SizedBox(height: 2),
                        Text(
                          tr('ID: {studentCode} · {studentEmail}', {'studentCode': widget.studentCode, 'studentEmail': widget.studentEmail}),
                          style: GoogleFonts.inter(
                            fontSize: 10,
                            color: secondaryTextColor,
                            fontWeight: FontWeight.w500,
                          ),
                        ),
                      ],
                    ),
                  ),
                ],
              ),
            ),
          ),

          // Segmented Tab Selector
          Container(
            margin: const EdgeInsets.symmetric(horizontal: 16, vertical: 6),
            padding: const EdgeInsets.all(4),
            decoration: BoxDecoration(
              color: pillBgColor,
              borderRadius: BorderRadius.circular(12),
              border: Border.all(color: borderColor),
            ),
            child: LayoutBuilder(
              builder: (context, constraints) {
                final width = constraints.maxWidth;
                final tabWidth = width / 2;
                return Stack(
                  children: [
                    // Sliding Selection Pill
                    AnimatedPositioned(
                      duration: const Duration(milliseconds: 250),
                      curve: Curves.easeInOut,
                      left: _activeTabIndex * tabWidth,
                      width: tabWidth,
                      top: 0,
                      bottom: 0,
                      child: Container(
                        decoration: BoxDecoration(
                          color: isDarkMode
                              ? const Color(0xFF2563EB)
                              : Colors.white,
                          borderRadius: BorderRadius.circular(8),
                          boxShadow: [
                            BoxShadow(
                              color: Colors.black.withValues(
                                alpha: isDarkMode ? 0.2 : 0.04,
                              ),
                              blurRadius: 4,
                              offset: const Offset(0, 2),
                            ),
                          ],
                        ),
                      ),
                    ),
                    // Tab Buttons
                    Row(
                      children: [
                        Expanded(
                          child: _buildSegmentButton(
                            0,
                            "Dashboard List",
                            Icons.qr_code_scanner,
                          ),
                        ),
                        Expanded(
                          child: _buildSegmentButton(
                            1,
                            "Attendance",
                            Icons.history,
                          ),
                        ),
                      ],
                    ),
                  ],
                );
              },
            ),
          ),

          if (widget.isDatabaseOffline || _sessionsFailed || _refreshFailed)
            NetworkErrorBanner(
              message: 'Network error loading data. Showing cached view.',
              onRetry: _retryConnection,
              retrying: _retryingNetwork,
            ),

          // Main View Render
          Expanded(
            child: PageView(
              controller: _pageController,
              onPageChanged: (idx) {
                setState(() => _activeTabIndex = idx);
              },
              children: [_buildCheckInTab(), _buildHistoryTab()],
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildSegmentButton(int index, String label, IconData icon) {
    final isSelected = _activeTabIndex == index;
    return Material(
      key: ValueKey('segment_material_$index'),
      type: MaterialType.transparency,
      child: InkWell(
        key: ValueKey('segment_inkwell_$index'),
        onTap: () {
          if (_activeTabIndex == index) return;
          setState(() => _activeTabIndex = index);
          _pageController.animateToPage(
            index,
            duration: const Duration(milliseconds: 300),
            curve: Curves.easeInOut,
          );
        },
        borderRadius: BorderRadius.circular(8),
        splashColor: const Color(0xFF2563EB).withValues(alpha: 0.08),
        highlightColor: Colors.transparent,
        child: Container(
          padding: const EdgeInsets.symmetric(vertical: 8),
          color: Colors
              .transparent, // Always transparent, background is drawn by the stack's pill
          child: Row(
            mainAxisAlignment: MainAxisAlignment.center,
            children: [
              Icon(
                icon,
                size: 14,
                color: isSelected
                    ? (Theme.of(context).brightness == Brightness.dark
                          ? Colors.white
                          : const Color(0xFF2563EB))
                    : (Theme.of(context).brightness == Brightness.dark
                          ? const Color(0xFFA0A0A0)
                          : const Color(0xFF64748B)),
              ),
              const SizedBox(width: 6),
              Text(
                tr(label),
                style: GoogleFonts.inter(
                  fontSize: 10,
                  fontWeight: isSelected ? FontWeight.bold : FontWeight.w500,
                  color: isSelected
                      ? (Theme.of(context).brightness == Brightness.dark
                            ? Colors.white
                            : const Color(0xFF0F172A))
                      : (Theme.of(context).brightness == Brightness.dark
                            ? const Color(0xFFA0A0A0)
                            : const Color(0xFF64748B)),
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildCheckInTab() {
    return BrandRefresh(
      onRefresh: () async {
        await widget.onSyncRequested();
        await fetchActiveSessions();
      },
      child: SingleChildScrollView(
        key: const ValueKey('check_in_tab'),
        physics: const AlwaysScrollableScrollPhysics(),
        padding: const EdgeInsets.all(16.0),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            _buildFaceVerificationNotice(),
            const SizedBox(height: 4),
            // Active Lectures from backend
            Text(
              tr('Available Session Windows'),
              style: GoogleFonts.spaceGrotesk(
                fontSize: 14,
                fontWeight: FontWeight.bold,
                color: Theme.of(context).brightness == Brightness.dark
                    ? Colors.white
                    : const Color(0xFF0F172A),
              ),
            ),
            const SizedBox(height: 8),
            (() {
              final now = ApiConfig.now;
              final todayName = _dayOfWeekName(now.weekday);
              final todayClasses = widget.studentSchedule.where((item) {
                return item['day'].toString().toLowerCase() ==
                    todayName.toLowerCase();
              }).toList();

              // Filter out classes that have already ended
              final remainingClasses = todayClasses.where((cls) {
                final endTimeStr = cls['endTime'].toString();
                final endDt = _parseTodayTime(endTimeStr);
                if (endDt == null) return true;
                return now.isBefore(endDt);
              }).toList();

              remainingClasses.sort(
                (a, b) => (a['startTime'] as String).compareTo(
                  b['startTime'] as String,
                ),
              );

              if (isLoadingSessions) {
                return ShimmerLoading(
                  isLoading: true,
                  child: Column(
                    children: List.generate(
                      1,
                      (index) => Container(
                        margin: const EdgeInsets.only(bottom: 12),
                        child: GlassCard(
                          child: Column(
                            crossAxisAlignment: CrossAxisAlignment.stretch,
                            children: [
                              Row(
                                mainAxisAlignment:
                                    MainAxisAlignment.spaceBetween,
                                children: [
                                  Container(
                                    width: 80,
                                    height: 14,
                                    decoration: BoxDecoration(
                                      color: Colors.grey.shade300,
                                      borderRadius: BorderRadius.circular(4),
                                    ),
                                  ),
                                  Container(
                                    width: 60,
                                    height: 14,
                                    decoration: BoxDecoration(
                                      color: Colors.grey.shade300,
                                      borderRadius: BorderRadius.circular(4),
                                    ),
                                  ),
                                ],
                              ),
                              const SizedBox(height: 12),
                              Container(
                                height: 18,
                                decoration: BoxDecoration(
                                  color: Colors.grey.shade300,
                                  borderRadius: BorderRadius.circular(4),
                                ),
                              ),
                              const SizedBox(height: 8),
                              Container(
                                width: 150,
                                height: 14,
                                decoration: BoxDecoration(
                                  color: Colors.grey.shade300,
                                  borderRadius: BorderRadius.circular(4),
                                ),
                              ),
                              const SizedBox(height: 16),
                              Container(
                                height: 38,
                                decoration: BoxDecoration(
                                  color: Colors.grey.shade300,
                                  borderRadius: BorderRadius.circular(8),
                                ),
                              ),
                            ],
                          ),
                        ),
                      ),
                    ),
                  ),
                );
              }

              if (sessionsError != null) {
                return GlassCard(
                  child: Padding(
                    padding: const EdgeInsets.symmetric(
                      vertical: 16.0,
                      horizontal: 8,
                    ),
                    child: Column(
                      children: [
                        const Icon(
                          Icons.cloud_off,
                          color: Color(0xFFEF4444),
                          size: 24,
                        ),
                        const SizedBox(height: 6),
                        Text(
                          tr(sessionsError!),
                          textAlign: TextAlign.center,
                          style: GoogleFonts.inter(
                            fontSize: 11,
                            color: const Color(0xFF64748B),
                          ),
                        ),
                        const SizedBox(height: 10),
                        OutlinedButton.icon(
                          onPressed: fetchActiveSessions,
                          icon: const Icon(Icons.refresh, size: 14),
                          label: Text(tr('Retry')),
                        ),
                      ],
                    ),
                  ),
                );
              }

              final List<Widget> cards = [];

              if (remainingClasses.isNotEmpty) {
                final cls = remainingClasses.first;
                final courseCode = cls['courseCode'].toString();
                final courseName = cls['courseName'].toString();
                final classGroup = cls['classGroup'].toString();
                final startTimeStr = cls['startTime'].toString();
                final endTimeStr = cls['endTime'].toString();
                final room = cls['room']?.toString() ?? '';

                final startDt = _parseTodayTime(startTimeStr);
                final endDt = _parseTodayTime(endTimeStr);

                // This slot's own open class (by meeting), never another open class of the same course and group.
                final activeSess = openClassForSlot(cls, activeSessions) ?? <String, dynamic>{};

                final bool isSessionOpen =
                    activeSess.isNotEmpty && activeSess['isOpen'] == true;
                final dynamic sessionId = activeSess.isNotEmpty
                    ? (activeSess['sessionId'] ?? activeSess['id'])
                    : null;

                final isThisSessionCheckedIn = activeSess.isNotEmpty
                    ? activeSess['alreadyCheckedIn'] == true
                    : widget.isCheckedInToday &&
                    widget.attendanceHistory.any(
                      (record) =>
                          record['courseCode'] == courseCode &&
                          attendanceOnDate(record, now) &&
                          record['status'] == 'Verified',
                    );

                bool classStarted = false;
                bool classEnded = false;
                String remainingHint = "";

                if (startDt != null && endDt != null) {
                  classStarted = !now.isBefore(startDt);
                  classEnded = !now.isBefore(endDt);

                  if (!classStarted) {
                    final diff = startDt.difference(now);
                    if (diff.inHours > 0) {
                      remainingHint =
                          tr('Class starts in {h}h {m}m', {'h': diff.inHours, 'm': diff.inMinutes % 60});
                    } else {
                      remainingHint = tr('Class starts in {m}m', {'m': diff.inMinutes});
                    }
                  } else if (!classEnded) {
                    final diff = endDt.difference(now);
                    if (diff.inHours > 0) {
                      remainingHint =
                          tr('Class ends in {h}h {m}m', {'h': diff.inHours, 'm': diff.inMinutes % 60});
                    } else {
                      remainingHint = tr('Class ends in {m}m', {'m': diff.inMinutes});
                    }
                  } else {
                    remainingHint =
                        tr('Class ended at {time}', {'time': _formatDisplayTime(endTimeStr)});
                  }
                }

                final rowState = checkInState(
                  activeSess.isEmpty ? null : activeSess,
                  classEnded ? 'after' : classStarted ? 'active' : 'before',
                );
                final bool canCheckIn =
                    isSessionOpen &&
                    rowState == ClassCheckInState.eligible &&
                    !classEnded &&
                    !isThisSessionCheckedIn;

                final Color themeColor =
                    isSessionOpen && classStarted && !classEnded
                    ? const Color(0xFF2563EB)
                    : const Color(0xFF94A3B8);

                cards.add(
                  Container(
                    margin: const EdgeInsets.only(bottom: 12),
                    child: GlassCard(
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.stretch,
                        children: [
                          Row(
                            mainAxisAlignment: MainAxisAlignment.spaceBetween,
                            children: [
                              Container(
                                padding: const EdgeInsets.symmetric(
                                  horizontal: 8,
                                  vertical: 3,
                                ),
                                decoration: BoxDecoration(
                                  color:
                                      isSessionOpen &&
                                          classStarted &&
                                          !classEnded
                                      ? const Color(0xFFEFF6FF)
                                      : const Color(0xFFF1F5F9),
                                  borderRadius: BorderRadius.circular(6),
                                ),
                                child: Text(
                                  tr(isThisSessionCheckedIn
                                      ? "COMPLETED"
                                      : isSessionOpen
                                      ? (classStarted
                                            ? (classEnded
                                                  ? "CLOSED"
                                                  : "ACTIVE WINDOW")
                                            : "UPCOMING (OPEN)")
                                      : "SESSION NOT ACTIVE"),
                                  style: GoogleFonts.inter(
                                    fontSize: 8,
                                    fontWeight: FontWeight.bold,
                                    color: isThisSessionCheckedIn
                                        ? const Color(0xFF10B981)
                                        : isSessionOpen &&
                                              classStarted &&
                                              !classEnded
                                        ? const Color(0xFF2563EB)
                                        : const Color(0xFF64748B),
                                  ),
                                ),
                              ),
                              Text(
                                tr('Tut Group: {classGroup}', {'classGroup': classGroup}),
                                style: GoogleFonts.inter(
                                  fontSize: 9,
                                  color:
                                      isSessionOpen &&
                                          classStarted &&
                                          !classEnded
                                      ? const Color(0xFF2563EB)
                                      : const Color(0xFF64748B),
                                  fontWeight: FontWeight.w700,
                                ),
                              ),
                            ],
                          ),
                          const SizedBox(height: 12),
                          Text(
                            "$courseCode - $courseName",
                            style: GoogleFonts.spaceGrotesk(
                              fontSize: 15,
                              fontWeight: FontWeight.bold,
                              color: const Color(0xFF1E293B),
                            ),
                          ),
                          const SizedBox(height: 4),
                          Text(
                            tr('{v} - {v2} · Room {room}', {'v': _formatDisplayTime(startTimeStr), 'v2': _formatDisplayTime(endTimeStr), 'room': room}),
                            style: GoogleFonts.inter(
                              fontSize: 10,
                              color: const Color(0xFF64748B),
                              fontWeight: FontWeight.w500,
                            ),
                          ),
                          if (remainingHint.isNotEmpty) ...[
                            const SizedBox(height: 6),
                            Row(
                              children: [
                                Icon(
                                  Icons.access_time,
                                  size: 11,
                                  color:
                                      isSessionOpen &&
                                          classStarted &&
                                          !classEnded
                                      ? const Color(0xFF2563EB)
                                      : const Color(0xFF94A3B8),
                                ),
                                const SizedBox(width: 4),
                                Text(
                                  tr(remainingHint),
                                  style: GoogleFonts.inter(
                                    fontSize: 9.5,
                                    fontWeight: FontWeight.w600,
                                    color:
                                        isSessionOpen &&
                                            classStarted &&
                                            !classEnded
                                        ? const Color(0xFF2563EB)
                                        : const Color(0xFF64748B),
                                  ),
                                ),
                              ],
                            ),
                          ],
                          const SizedBox(height: 16),

                          isThisSessionCheckedIn
                              ? Container(
                                  padding: const EdgeInsets.symmetric(
                                    vertical: 10,
                                  ),
                                  decoration: BoxDecoration(
                                    color: const Color(0xFFECFDF5),
                                    borderRadius: BorderRadius.circular(12),
                                    border: Border.all(
                                      color: const Color(
                                        0xFF10B981,
                                      ).withValues(alpha: 0.2),
                                    ),
                                  ),
                                  child: Row(
                                    mainAxisAlignment: MainAxisAlignment.center,
                                    children: [
                                      const Icon(
                                        Icons.check_circle_outline,
                                        color: Color(0xFF10B981),
                                        size: 16,
                                      ),
                                      const SizedBox(width: 6),
                                      Text(
                                        tr('CHECK-IN REGISTERED'),
                                        style: GoogleFonts.inter(
                                          fontSize: 10,
                                          fontWeight: FontWeight.bold,
                                          color: const Color(0xFF10B981),
                                        ),
                                      ),
                                    ],
                                  ),
                                )
                              : ElevatedButton.icon(
                                  onPressed: !canCheckIn
                                      ? null
                                      : () {
      // A local function, so a failed check-in can offer Try again with this same scan.
      Future<void> openScan() async {
        var scanFailed = false;

                                          await Navigator.push(
                                            context,
                                            MaterialPageRoute(
                                              builder: (context) => FaceScannerScreen(
                                                title: tr('{courseCode} Check-In', {'courseCode': courseCode}),
                                                sessionId: sessionId.toString(),
                                                authToken: widget.authToken,
                                                apiBaseUrl: ApiConfig.getEffectiveUrl(),
                                                onScanComplete:
                                                    (
                                                      imageBase64,
                                                      livenessPassed, {
                                                      int? challengeMs,
                                                      String? challengeToken,
                                                    }) {
                                                      if (imageBase64 == null ||
                                                          imageBase64.isEmpty ||
                                                          !livenessPassed) {
                                                        scanFailed = true;
                                                        return;
                                                      }
                                                      widget.onCheckInComplete(
                                                        sessionId!,
                                                        courseCode,
                                                        courseName,
                                                        imageBase64,
                                                        livenessPassed,
                                                        challengeMs:
                                                            challengeMs,
                                                        extraDetails: {
                                                          'challenge_token': challengeToken,
'retry': openScan,
                                                          'timeSlot':
                                                              "$startTimeStr - $endTimeStr",
                                                          'room': room,
                                                          'classGroup':
                                                              classGroup,
                                                          'lecturerName':
                                                              activeSess['createdByName'] ??
                                                              activeSess['lecturerName'] ??
                                                              cls['lecturerName'],
                                                          'lecturerRole':
                                                              activeSess['createdRole'] ??
                                                              activeSess['lecturerRole'] ??
                                                              cls['lecturerRole'],
                                                        },
                                                      );
                                                    },
                                              ),
                                            ),
                                          );
                                        
        if (scanFailed && mounted) {
          showCheckInFailedDialog(
            context,
            message: 'Check-in cancelled: face scan or liveness was not completed.',
            onRetry: openScan,
          );
        }
      }

      openScan();
},
                                  icon: Icon(
                                    isSessionOpen
                                        ? (classStarted
                                              ? (classEnded
                                                    ? Icons.lock_clock
                                                    : Icons.qr_code_scanner)
                                              : Icons.lock_clock)
                                        : Icons.lock_clock,
                                    size: 14,
                                  ),
                                  label: Text(
                                    tr(isSessionOpen
                                        ? (classStarted
                                              ? (classEnded
                                                    ? "Attendance Closed"
                                                    : "Perform Face & WiFi Check-In")
                                              : tr('Opens at {time}', {'time': _formatDisplayTime(startTimeStr)}))
                                        : "Session Not Open"),
                                  ),
                                  style: ElevatedButton.styleFrom(
                                    backgroundColor: themeColor,
                                    foregroundColor: Colors.white,
                                    disabledBackgroundColor: const Color(
                                      0xFFCBD5E1,
                                    ),
                                    disabledForegroundColor: const Color(
                                      0xFF94A3B8,
                                    ),
                                    padding: const EdgeInsets.symmetric(
                                      vertical: 14,
                                    ),
                                    shape: RoundedRectangleBorder(
                                      borderRadius: BorderRadius.circular(12),
                                    ),
                                    elevation: canCheckIn ? 2 : 0,
                                    textStyle: GoogleFonts.inter(
                                      fontSize: 11.5,
                                      fontWeight: FontWeight.bold,
                                    ),
                                  ),
                                ),
                        ],
                      ),
                    ),
                  ),
                );
              }

              if (cards.isEmpty) {
                return GlassCard(
                  child: Padding(
                    padding: const EdgeInsets.symmetric(vertical: 16.0),
                    child: Center(
                      child: Column(
                        children: [
                          const Icon(
                            Icons.notifications_none,
                            color: Color(0xFF94A3B8),
                            size: 24,
                          ),
                          const SizedBox(height: 6),
                          Text(
                            tr('No active session windows available at this time.'),
                            style: GoogleFonts.inter(
                              fontSize: 11,
                              color: const Color(0xFF64748B),
                            ),
                          ),
                        ],
                      ),
                    ),
                  ),
                );
              }

              return Column(children: cards);
            })(),
            const SizedBox(height: 20),
            _buildTodayTimetableSection(),
            const SizedBox(height: 20),
            CourseNoticesSection(announcements: widget.announcements),
            const SizedBox(height: 16),
          ],
        ),
      ),
    );
  }

  Future<void> _fetchLiveNotifications({bool showToast = true}) async {
    final token = widget.authToken, server = ApiConfig.getEffectiveUrl();
    try {
      final response = await _authedGet('/notifications');
      if (!mounted || token != widget.authToken || server != ApiConfig.getEffectiveUrl() || response.statusCode != 200) return;
      final items = jsonDecode(response.body) as List<dynamic>;
      final notifications = items
          .map((item) => Map<String, dynamic>.from(item as Map))
          .toList();
      if (jsonEncode(_notifications) != jsonEncode(notifications)) {
        setState(() => _notifications = notifications);
      }
      if (!showToast) return;
      // A new notice pops up as a normal phone notification, only while the app is open and the General Settings switches
      // allow it. Every notice is remembered once, even with the switches off, so turning them on later shows no backlog.
      final prefs = await SharedPreferences.getInstance();
      if (!mounted || token != widget.authToken || server != ApiConfig.getEffectiveUrl()) return;
      final allowed = !_alertBaseline && WidgetsBinding.instance.lifecycleState == AppLifecycleState.resumed &&
          prefs.getBool('notifications_enabled') != false && prefs.getBool('in_app_notifications') != false;
      _alertBaseline = false;
      for (final item in notifications) {
        if (_shownNotificationIds.add('${item['id']}') && allowed && item['is_read'] != true) {
          unawaited(MobilePush.showOnPhone('${item['id']}', tr(item['title'] ?? 'Attendance update'), tr(item['body'] ?? ''), authToken: token));
        }
      }
    } catch (_) {
      // Live alerts are additive; a failed poll must not disturb the dashboard.
    }
  }

  Future<void> _openNotificationsScreen() async {
    final updated = await Navigator.push<List<Map<String, dynamic>>>(
      context,
      MaterialPageRoute(
        builder: (_) => NotificationsScreen(
          authToken: widget.authToken,
          apiBaseUrl: ApiConfig.getEffectiveUrl(),
          initialNotifications: _notifications,
        ),
      ),
    );
    if (!mounted || updated == null) return;
    setState(() => _notifications = updated);
  }

  Widget _buildTodayTimeline(List<Map<String, dynamic>> classes) {
    if (classes.isEmpty) return const SizedBox.shrink();
    final dark = Theme.of(context).brightness == Brightness.dark;
    return Row(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: classes.map((meeting) {
        final start = _parseTodayTime(meeting['startTime']);
        final end = _parseTodayTime(meeting['endTime']);
        final now = ApiConfig.now;
        final active =
            start != null &&
            end != null &&
            !now.isBefore(start) &&
            now.isBefore(end);
        final finished = end != null && !now.isBefore(end);
        final color = active
            ? const Color(0xFF2563EB)
            : finished
            ? const Color(0xFF64748B)
            : const Color(0xFFCBD5E1);
        return Expanded(
          child: Padding(
            padding: const EdgeInsets.symmetric(horizontal: 3),
            child: Column(
              children: [
                AnimatedContainer(
                  duration: MediaQuery.disableAnimationsOf(context) ? Duration.zero : const Duration(milliseconds: 260),
                  height: 5,
                  decoration: BoxDecoration(
                    color: color,
                    borderRadius: BorderRadius.circular(8),
                  ),
                ),
                const SizedBox(height: 6),
                Text(
                  tr(meeting['courseCode']?.toString() ?? ''),
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: GoogleFonts.inter(
                    fontSize: 8.5,
                    fontWeight: FontWeight.w800,
                    color: active || finished
                        ? color
                        : dark
                        ? const Color(0xFFA0A0A0)
                        : const Color(0xFF64748B),
                  ),
                ),
                const SizedBox(height: 2),
                Text(
                  tr(_formatDisplayTime(meeting['startTime'])),
                  maxLines: 1,
                  style: GoogleFonts.inter(
                    fontSize: 8,
                    color: const Color(0xFF94A3B8),
                  ),
                ),
              ],
            ),
          ),
        );
      }).toList(),
    );
  }

  Widget _buildHistoryTab() {
    final now = ApiConfig.now;
    final dayAbbrev = const [
      'Mon',
      'Tue',
      'Wed',
      'Thu',
      'Fri',
      'Sat',
      'Sun',
    ][now.weekday - 1];
    final monthAbbrev = _monthAbbreviation(now.month);
    final todayLabelStr =
        tr('{day}, {date} {month} {year} (today)', {'day': tr(dayAbbrev), 'date': now.day, 'month': tr(monthAbbrev), 'year': now.year});

    final reportDayOfWeek = _dayOfWeekName(now.weekday);
    final reportMonthName = _monthFullName(now.month);
    final reportDateLabelStr =
        "$reportDayOfWeek, $reportMonthName ${now.day}, ${now.year}";

    final todayClasses = getClassesForDate(now);
    final todayClassCount = todayClasses.length;
    final rawMarkedCount = getMarkedCountForDate(now);
    final markedCount = rawMarkedCount > todayClassCount
        ? todayClassCount
        : rawMarkedCount;
    final remainingCount = todayClassCount - markedCount;
    final hasRemainingClasses = remainingCount > 0;

    // Today's scheduled class window (drives the Live Attendance times + button gating).
    final todaySession = getTodaySessionWindow();
    final sessionStatus = windowStatus(todaySession);
    final sessionStartLabel = _formatDisplayTime(todaySession?['startTime']);
    final sessionEndLabel = _formatDisplayTime(todaySession?['endTime']);
    // The exact class to check in to: today's timetable class matched by its meeting; with none open, a replacement class
    // the server says is running now. Never "the first open class of the course" (a Tutorial and the Practical after it
    // can both be open, the second one waiting for its start).
    final slotClass = openClassForSlot(todaySession, activeSessions);
    final matchingOpenSession = slotClass ?? runningUnscheduledClass(activeSessions);
    final classState = checkInState(matchingOpenSession, slotClass == null && matchingOpenSession != null ? 'active' : sessionStatus);
    final hasCheckedInToday = classState == ClassCheckInState.checkedIn;
    final todayCheckInTime = hasCheckedInToday ? getTodayCheckInTime() : "-";
    // A previous class check-in must not block the next class today.
    final canClockIn = classState == ClassCheckInState.eligible;

    final filteredLogs = widget.attendanceHistory.where((log) {
      if (_attendanceFilterIndex == 0) {
        return log['date'].toString().toLowerCase().contains('today');
      }
      return true;
    }).toList();

    return BrandRefresh(
      onRefresh: () async {
        await widget.onSyncRequested();
        await fetchActiveSessions();
      },
      child: SingleChildScrollView(
        key: const ValueKey('history_tab'),
        physics: const AlwaysScrollableScrollPhysics(),
        padding: const EdgeInsets.all(16.0),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            _buildFaceVerificationNotice(),
            // 1. Daily Attendance Report Section
            Text(
              tr('Daily Attendance Report'),
              style: GoogleFonts.spaceGrotesk(
                fontSize: 15,
                fontWeight: FontWeight.bold,
                color: Theme.of(context).brightness == Brightness.dark
                    ? Colors.white
                    : const Color(0xFF0F172A),
              ),
            ),
            const SizedBox(height: 2),
            Text(
              tr(reportDateLabelStr),
              style: GoogleFonts.inter(
                fontSize: 11,
                fontWeight: FontWeight.w500,
                color: Theme.of(context).brightness == Brightness.dark
                    ? const Color(0xFFA0A0A0)
                    : const Color(0xFF64748B),
              ),
            ),
            const SizedBox(height: 12),

            Row(
              children: [
                Expanded(
                  child: Container(
                    padding: const EdgeInsets.symmetric(vertical: 14),
                    decoration: BoxDecoration(
                      color: Theme.of(context).brightness == Brightness.dark
                          ? const Color(0xFF222222)
                          : const Color(0xFFEFF6FF),
                      borderRadius: BorderRadius.circular(16),
                      border: Border.all(
                        color: Theme.of(context).brightness == Brightness.dark
                            ? const Color(0xFF333333)
                            : const Color(0xFFBFDBFE).withValues(alpha: 0.5),
                      ),
                    ),
                    child: Column(
                      children: [
                        Text(
                          tr('Marked'),
                          style: GoogleFonts.inter(
                            fontSize: 11,
                            color: const Color(0xFF2563EB),
                            fontWeight: FontWeight.bold,
                          ),
                        ),
                        const SizedBox(height: 4),
                        Text(
                          "$markedCount",
                          style: GoogleFonts.spaceGrotesk(
                            fontSize: 22,
                            fontWeight: FontWeight.bold,
                            color:
                                Theme.of(context).brightness == Brightness.dark
                                ? Colors.white
                                : const Color(0xFF0F172A),
                          ),
                        ),
                        const SizedBox(height: 2),
                        Text(
                          tr('of {todayClassCount} today', {'todayClassCount': todayClassCount}),
                          style: GoogleFonts.inter(
                            fontSize: 9,
                            color: const Color(0xFF64748B),
                            fontWeight: FontWeight.w600,
                          ),
                        ),
                      ],
                    ),
                  ),
                ),
                const SizedBox(width: 12),
                Expanded(
                  child: Container(
                    padding: const EdgeInsets.symmetric(vertical: 14),
                    decoration: BoxDecoration(
                      color: Theme.of(context).brightness == Brightness.dark
                          ? const Color(0xFF222222)
                          : const Color(0xFFEFF6FF),
                      borderRadius: BorderRadius.circular(16),
                      border: Border.all(
                        color: Theme.of(context).brightness == Brightness.dark
                            ? const Color(0xFF333333)
                            : const Color(0xFFBFDBFE).withValues(alpha: 0.5),
                      ),
                    ),
                    child: Column(
                      children: [
                        Text(
                          tr('Remaining'),
                          style: GoogleFonts.inter(
                            fontSize: 11,
                            color: hasRemainingClasses
                                ? const Color(0xFFF59E0B)
                                : const Color(0xFF10B981),
                            fontWeight: FontWeight.bold,
                          ),
                        ),
                        const SizedBox(height: 4),
                        Text(
                          "$remainingCount",
                          style: GoogleFonts.spaceGrotesk(
                            fontSize: 22,
                            fontWeight: FontWeight.bold,
                            color: hasRemainingClasses
                                ? const Color(0xFFF59E0B)
                                : const Color(0xFF10B981),
                          ),
                        ),
                        const SizedBox(height: 2),
                        Text(
                          tr(hasRemainingClasses ? "still to attend" : "all done"),
                          style: GoogleFonts.inter(
                            fontSize: 9,
                            color: const Color(0xFF64748B),
                            fontWeight: FontWeight.w600,
                          ),
                        ),
                      ],
                    ),
                  ),
                ),
              ],
            ),
            const SizedBox(height: 12),
            Container(
              width: double.infinity,
              padding: const EdgeInsets.symmetric(horizontal: 13, vertical: 11),
              decoration: BoxDecoration(
                color:
                    (hasRemainingClasses
                            ? const Color(0xFFF59E0B)
                            : const Color(0xFF10B981))
                        .withValues(alpha: .09),
                borderRadius: BorderRadius.circular(14),
                border: Border.all(
                  color:
                      (hasRemainingClasses
                              ? const Color(0xFFF59E0B)
                              : const Color(0xFF10B981))
                          .withValues(alpha: .22),
                ),
              ),
              child: Row(
                children: [
                  Icon(
                    hasRemainingClasses
                        ? Icons.notifications_active_rounded
                        : Icons.task_alt_rounded,
                    color: hasRemainingClasses
                        ? const Color(0xFFF59E0B)
                        : const Color(0xFF10B981),
                    size: 19,
                  ),
                  const SizedBox(width: 10),
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          tr(todayClassCount == 0
                              ? "No classes today"
                              : hasRemainingClasses
                              ? (remainingCount == 1 ? tr('1 class left today') : tr('{n} classes left today', {'n': remainingCount}))
                              : "All classes marked"),
                          style: GoogleFonts.inter(
                            fontSize: 11,
                            fontWeight: FontWeight.w800,
                            color:
                                Theme.of(context).brightness == Brightness.dark
                                ? Colors.white
                                : const Color(0xFF1E293B),
                          ),
                        ),
                        if (hasRemainingClasses) ...[
                          const SizedBox(height: 2),
                          Text(
                            tr('Check the next class time.'),
                            style: GoogleFonts.inter(
                              fontSize: 9.5,
                              color: const Color(0xFF64748B),
                            ),
                          ),
                        ],
                      ],
                    ),
                  ),
                ],
              ),
            ),
            const SizedBox(height: 24),

            // 2. Live Attendance Section
            Text(
              tr('Live attendance'),
              style: GoogleFonts.spaceGrotesk(
                fontSize: 14,
                fontWeight: FontWeight.bold,
                color: Theme.of(context).brightness == Brightness.dark
                    ? Colors.white
                    : const Color(0xFF0F172A),
              ),
            ),
            const SizedBox(height: 8),

            GlassCard(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Row(
                    children: [
                      const Icon(
                        Icons.calendar_today_outlined,
                        size: 14,
                        color: Color(0xFF64748B),
                      ),
                      const SizedBox(width: 8),
                      Expanded(
                        child: Text(
                          tr(todayLabelStr),
                          style: GoogleFonts.inter(
                            fontSize: 14,
                            fontWeight: FontWeight.w700,
                            color:
                                Theme.of(context).brightness == Brightness.dark
                                ? Colors.white
                                : const Color(0xFF1E293B),
                          ),
                        ),
                      ),
                      Container(
                        padding: const EdgeInsets.symmetric(
                          horizontal: 9,
                          vertical: 5,
                        ),
                        decoration: BoxDecoration(
                          color:
                              (sessionStatus == 'active'
                                      ? const Color(0xFF2563EB)
                                      : const Color(0xFF64748B))
                                  .withValues(alpha: .1),
                          borderRadius: BorderRadius.circular(20),
                        ),
                        child: Text(
                          tr(classState == ClassCheckInState.checkedIn
                              ? 'Checked in'
                              : classState == ClassCheckInState.eligible
                              ? 'Check-in open'
                              : classState == ClassCheckInState.waiting
                              ? 'Check-in opens at class start'
                              : sessionStatus == 'active'
                              ? 'Current class'
                              : sessionStatus == 'before'
                              ? 'Next class'
                              : sessionStatus == 'after'
                              ? 'Classes finished'
                              : 'No class'),
                          style: GoogleFonts.inter(
                            fontSize: 12,
                            fontWeight: FontWeight.w800,
                            color: sessionStatus == 'active'
                                ? const Color(0xFF2563EB)
                                : const Color(0xFF64748B),
                          ),
                        ),
                      ),
                    ],
                  ),
                  const SizedBox(height: 12),
                  const _CurrentTime(),
                  const SizedBox(height: 14),
                  if (todaySession != null) ...[
                    Row(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Container(
                          width: 42,
                          height: 42,
                          decoration: BoxDecoration(
                            color: const Color(
                              0xFF2563EB,
                            ).withValues(alpha: .1),
                            borderRadius: BorderRadius.circular(13),
                          ),
                          child: const Icon(
                            Icons.school_rounded,
                            color: Color(0xFF2563EB),
                            size: 21,
                          ),
                        ),
                        const SizedBox(width: 11),
                        Expanded(
                          child: Column(
                            crossAxisAlignment: CrossAxisAlignment.start,
                            children: [
                              Text(
                                tr(todaySession['courseCode']?.toString() ?? ''),
                                style: GoogleFonts.spaceGrotesk(
                                  fontSize: 14,
                                  fontWeight: FontWeight.w800,
                                ),
                              ),
                              Text(
                                tr(todaySession['courseName']?.toString() ?? ''),
                                softWrap: true,
                                style: GoogleFonts.inter(
                                  fontSize: 14,
                                  color: const Color(0xFF64748B),
                                ),
                              ),
                            ],
                          ),
                        ),
                      ],
                    ),
                    const SizedBox(height: 12),
                    Wrap(
                      spacing: 7,
                      runSpacing: 7,
                      children: [
                        _LiveDetailChip(
                          icon: Icons.category_outlined,
                          label: todaySession['group']?.toString() ?? 'Class',
                        ),
                        _LiveDetailChip(
                          icon: Icons.groups_2_outlined,
                          label: todaySession['classGroup'] == 'All'
                              ? 'All students'
                              : todaySession['classGroup']?.toString() ?? '-',
                        ),
                        _LiveDetailChip(
                          icon: Icons.location_on_outlined,
                          label: todaySession['room']?.toString() ?? '-',
                        ),
                        _LiveDetailChip(
                          icon: Icons.schedule_rounded,
                          label: '$sessionStartLabel – $sessionEndLabel',
                        ),
                      ],
                    ),
                    const SizedBox(height: 14),
                    _LiveCountdown(
                      startTime: todaySession['startTime']?.toString(),
                      endTime: todaySession['endTime']?.toString(),
                    ),
                    const SizedBox(height: 16),
                  ] else
                    Padding(
                      padding: const EdgeInsets.symmetric(vertical: 10),
                      child: Column(
                        children: [
                          Container(
                            width: 46,
                            height: 46,
                            decoration: BoxDecoration(
                              color: const Color(0xFF2563EB).withValues(alpha: Theme.of(context).brightness == Brightness.dark ? .18 : .08),
                              shape: BoxShape.circle,
                            ),
                            child: const Icon(Icons.event_available_rounded, color: Color(0xFF2563EB), size: 22),
                          ),
                          const SizedBox(height: 8),
                          Text(
                            tr('No scheduled class today'),
                            textAlign: TextAlign.center,
                            style: GoogleFonts.inter(
                              fontSize: 13.5,
                              fontWeight: FontWeight.w700,
                              color: Theme.of(context).brightness == Brightness.dark ? Colors.white : const Color(0xFF0F172A),
                            ),
                          ),
                        ],
                      ),
                    ),
                  if (todayClasses.isNotEmpty) ...[
                    Text(
                      tr('Today’s progress'),
                      style: GoogleFonts.inter(
                        fontSize: 12,
                        fontWeight: FontWeight.w800,
                        color: const Color(0xFF64748B),
                      ),
                    ),
                    const SizedBox(height: 9),
                    _buildTodayTimeline(todayClasses),
                    const SizedBox(height: 16),
                  ],

                  AttendanceGuidance(recorded: hasCheckedInToday, open: canClockIn, faceRegistered: widget.isFaceRegistered),
                  const SizedBox(height: 16),
                  ElevatedButton.icon(
                    onPressed: (!hasCheckedInToday && !canClockIn)
                        ? null // disabled outside the class window / no class
                        : () {
      // A local function, so a failed check-in can offer Try again with this same scan.
      Future<void> openScan() async {
        var scanFailed = false;

                            if (hasCheckedInToday) {
                              ScaffoldMessenger.of(context).showSnackBar(
                                SnackBar(
                                  content: Text(
                                    tr('You have already checked in today at {todayCheckInTime}!', {'todayCheckInTime': todayCheckInTime}),
                                  ),
                                  backgroundColor: const Color(0xFF10B981),
                                ),
                              );
                              return;
                            }

                            await Navigator.push(
                              context,
                              MaterialPageRoute(
                                builder: (context) => FaceScannerScreen(
                                  title: tr('Daily Attendance Scan'),
                                  sessionId: matchingOpenSession!['sessionId'].toString(),
                                  authToken: widget.authToken,
                                  apiBaseUrl: ApiConfig.getEffectiveUrl(),
                                  onScanComplete:
                                      (
                                        imageBase64,
                                        livenessPassed, {
                                        int? challengeMs,
                                        String? challengeToken,
                                      }) {
                                        if (imageBase64 == null ||
                                            imageBase64.isEmpty ||
                                            !livenessPassed) {
                                          scanFailed = true;
                                          return;
                                        }
                                        if (activeSessions.isEmpty) {
                                          ScaffoldMessenger.of(
                                            context,
                                          ).showSnackBar(
                                            SnackBar(
                                              content: Text(
                                                tr('No open session to check in to right now.'),
                                              ),
                                              backgroundColor: Color(
                                                0xFFF59E0B,
                                              ),
                                            ),
                                          );
                                          return;
                                        }
                                        final session = matchingOpenSession;
                                        widget.onCheckInComplete(
                                          session['sessionId'],
                                          session['courseCode'],
                                          session['courseName'],
                                          imageBase64,
                                          livenessPassed,
                                          challengeMs: challengeMs,
                                          extraDetails: {
                                            'challenge_token': challengeToken,
                                            'retry': openScan,
                                            if (identical(session, slotClass)) 'timeSlot': '$sessionStartLabel - $sessionEndLabel',
                                            'room': session['room'],
                                            'classGroup': session['classGroup'],
                                            'lecturerName': session['createdByName'] ?? session['lecturerName'],
                                            'lecturerRole': session['createdRole'] ?? session['lecturerRole'],
                                          },
                                        );
                                      },
                                ),
                              ),
                            );
                          
        if (scanFailed && mounted) {
          showCheckInFailedDialog(
            context,
            message: 'Check-in cancelled: face scan or liveness was not completed.',
            onRetry: openScan,
          );
        }
      }

      openScan();
},
                    icon: Icon(
                      hasCheckedInToday
                          ? Icons.check_circle
                          : (canClockIn
                                ? Icons.qr_code_scanner
                                : Icons.lock_clock),
                      size: 14,
                    ),
                    label: Text(
                      tr(hasCheckedInToday
                          ? "Attendance recorded"
                          : sessionStatus == 'active' &&
                                matchingOpenSession != null
                          ? "Check in"
                          : sessionStatus == 'active' && isLoadingSessions
                          ? "Checking session..."
                          : sessionStatus == 'active'
                          ? "Session unavailable"
                          : sessionStatus == 'before'
                          ? tr('Opens at {time}', {'time': sessionStartLabel})
                          : sessionStatus == 'after'
                          ? "Attendance closed"
                          : "No class today"),
                    ),
                    style: ElevatedButton.styleFrom(
                      backgroundColor: hasCheckedInToday
                          ? const Color(0xFF10B981)
                          : const Color(0xFF2563EB),
                      foregroundColor: Colors.white,
                      // Unavailable reads as a quiet grey state, not a heavy slab.
                      disabledBackgroundColor: Theme.of(context).brightness == Brightness.dark ? const Color(0xFF2D2D2D) : const Color(0xFFEEF2F7),
                      disabledForegroundColor: Theme.of(context).brightness == Brightness.dark ? const Color(0xFFA0A0A0) : const Color(0xFF64748B),
                      padding: const EdgeInsets.symmetric(vertical: 14),
                      shape: RoundedRectangleBorder(
                        borderRadius: BorderRadius.circular(14),
                      ),
                      elevation: 0,
                      textStyle: GoogleFonts.inter(
                        fontSize: 14,
                        fontWeight: FontWeight.bold,
                      ),
                    ),
                  ),
                ],
              ),
            ),
            const SizedBox(height: 24),

            // 3. Attendance Log Section
            Row(
              mainAxisAlignment: MainAxisAlignment.spaceBetween,
              children: [
                Text(
                  tr('Attendance Log'),
                  style: GoogleFonts.spaceGrotesk(
                    fontSize: 14,
                    fontWeight: FontWeight.bold,
                    color: Theme.of(context).brightness == Brightness.dark
                        ? Colors.white
                        : const Color(0xFF0F172A),
                  ),
                ),
                Row(
                  children: [
                    _buildFilterChip("Today", 0),
                    const SizedBox(width: 8),
                    _buildFilterChip("Overall", 1),
                  ],
                ),
              ],
            ),
            const SizedBox(height: 10),

            if (_attendanceFilterIndex == 0)
              (filteredLogs.isEmpty
                  ? GlassCard(
                      child: Padding(
                        padding: const EdgeInsets.symmetric(vertical: 24.0),
                        child: Center(
                          child: Text(
                            tr('No attendance logs recorded today.'),
                            style: GoogleFonts.inter(
                              fontSize: 11,
                              color: const Color(0xFF94A3B8),
                            ),
                          ),
                        ),
                      ),
                    )
                  : ListView.separated(
                      shrinkWrap: true,
                      physics: const NeverScrollableScrollPhysics(),
                      itemCount: filteredLogs.length,
                      separatorBuilder: (context, index) =>
                          const SizedBox(height: 10),
                      itemBuilder: (context, index) {
                        final log = filteredLogs[index];
                        final isVerified = log['status'] == 'Verified';
                        final isExcused = log['status'] == 'Excused';
                        final courseCode = log['courseCode']
                            .toString()
                            .toUpperCase();
                        final courseName = log['courseName']
                            .toString()
                            .toUpperCase();
                        final firstChar = courseCode.isNotEmpty
                            ? courseCode.substring(0, 1)
                            : "C";

                        final logDate = log['date'].toString();
                        final timePart = logDate.contains(',')
                            ? logDate.split(',').last.trim()
                            : logDate;
                        final timeRoomHeader =
                            tr('{time}, Room {room}', {'time': timePart, 'room': log['group']});

                        final footerLabel = isVerified
                            ? tr('Registered at {time}', {'time': timePart})
                            : isExcused
                            ? "Excused (approved leave)"
                            : "Absent";

                        String lecturerName = "DR. WONG KANG SHIANG";
                        if (courseCode.contains('GEN') ||
                            courseCode.contains('T_')) {
                          lecturerName = "JULIAN GOH TOK MIN";
                        }

                        return GlassCard(
                          padding: const EdgeInsets.symmetric(
                            horizontal: 14,
                            vertical: 12,
                          ),
                          child: Row(
                            crossAxisAlignment: CrossAxisAlignment.start,
                            children: [
                              CircleAvatar(
                                radius: 16,
                                backgroundColor: const Color(
                                  0xFF2563EB,
                                ).withValues(alpha: 0.1),
                                child: Text(
                                  tr(firstChar),
                                  style: GoogleFonts.spaceGrotesk(
                                    fontSize: 12,
                                    fontWeight: FontWeight.bold,
                                    color: const Color(0xFF2563EB),
                                  ),
                                ),
                              ),
                              const SizedBox(width: 12),
                              Expanded(
                                child: Column(
                                  crossAxisAlignment: CrossAxisAlignment.start,
                                  children: [
                                    Text(
                                      tr(timeRoomHeader),
                                      style: GoogleFonts.inter(
                                        fontSize: 9,
                                        fontWeight: FontWeight.w600,
                                        color: const Color(0xFF2563EB),
                                      ),
                                    ),
                                    const SizedBox(height: 3),
                                    Text(
                                      "$courseName ($courseCode)",
                                      style: GoogleFonts.spaceGrotesk(
                                        fontSize: 11,
                                        fontWeight: FontWeight.bold,
                                        color:
                                            Theme.of(context).brightness ==
                                                Brightness.dark
                                            ? Colors.white
                                            : const Color(0xFF0F172A),
                                      ),
                                    ),
                                    const SizedBox(height: 6),
                                    Row(
                                      children: [
                                        const Icon(
                                          Icons.person_outline,
                                          size: 11,
                                          color: Color(0xFF64748B),
                                        ),
                                        const SizedBox(width: 4),
                                        Text(
                                          tr(lecturerName),
                                          style: GoogleFonts.inter(
                                            fontSize: 9.5,
                                            fontWeight: FontWeight.w500,
                                            color: const Color(0xFF64748B),
                                          ),
                                        ),
                                      ],
                                    ),
                                  ],
                                ),
                              ),
                              const SizedBox(width: 8),
                              Column(
                                mainAxisAlignment: MainAxisAlignment.end,
                                crossAxisAlignment: CrossAxisAlignment.end,
                                children: [
                                  const SizedBox(height: 26),
                                  Text(
                                    tr(footerLabel),
                                    style: GoogleFonts.inter(
                                      fontSize: 9,
                                      fontWeight: FontWeight.bold,
                                      color: isVerified
                                          ? const Color(0xFF10B981)
                                          : isExcused
                                          ? const Color(0xFF64748B)
                                          : const Color(0xFFEF4444),
                                    ),
                                  ),
                                ],
                              ),
                            ],
                          ),
                        );
                      },
                    ))
            else
              _buildOverallCoursesTab(),
          ],
        ),
      ),
    );
  }

  List<Map<String, dynamic>> _getOverallCourseStats() => currentCourseStats(widget.studentSchedule, ApiConfig.now);

  Widget _buildCircularPercentage(double? percentage) {
    if (percentage == null) {
      return SizedBox(
        height: 48,
        width: 48,
        child: Center(
          child: Text(
            tr('No data'),
            textAlign: TextAlign.center,
            style: GoogleFonts.inter(fontSize: 9, fontWeight: FontWeight.bold, color: const Color(0xFF94A3B8)),
          ),
        ),
      );
    }
    final Color color;
    if (percentage < 80.0) {
      color = const Color(0xFFEF4444);
    } else if (percentage < 90.0) {
      color = const Color(0xFFF59E0B);
    } else {
      color = const Color(0xFF10B981);
    }

    return SizedBox(
      height: 48,
      width: 48,
      child: Stack(
        alignment: Alignment.center,
        children: [
          CircularProgressIndicator(
            value: percentage / 100.0,
            strokeWidth: 4.5,
            backgroundColor: color.withValues(alpha: 0.1),
            valueColor: AlwaysStoppedAnimation<Color>(color),
          ),
          Text(
            "${percentage.toInt()}%",
            style: GoogleFonts.spaceGrotesk(
              fontSize: 11,
              fontWeight: FontWeight.bold,
              color: color,
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildOverallCoursesTab() {
    final overallStats = _getOverallCourseStats();

    if (overallStats.isEmpty) {
      return GlassCard(
        child: Padding(
          padding: const EdgeInsets.symmetric(vertical: 24.0),
          child: Center(
            child: Text(
              tr('No current courses assigned.'),
              style: GoogleFonts.inter(
                fontSize: 11,
                color: const Color(0xFF94A3B8),
              ),
            ),
          ),
        ),
      );
    }

    return ListView.separated(
      shrinkWrap: true,
      physics: const NeverScrollableScrollPhysics(),
      itemCount: overallStats.length,
      separatorBuilder: (context, index) => const SizedBox(height: 10),
      itemBuilder: (context, index) {
        final course = overallStats[index];
        final courseCode = course['courseCode'].toString().toUpperCase();
        final courseName = course['courseName'].toString().toUpperCase();
        final percentage = courseRate(course, course['percentage']);

        return InkWell(
          borderRadius: BorderRadius.circular(20),
          onTap: () => Navigator.push(
            context,
            MaterialPageRoute(
              builder: (_) => OverallAttendanceScreen(
                authToken: widget.authToken,
                apiBaseUrl: ApiConfig.getEffectiveUrl(),
                courseCode: courseCode,
                courseName: courseName,
                courseSchedule: widget.studentSchedule
                    .where(
                      (meeting) =>
                          meeting['courseCode']?.toString().toUpperCase() ==
                          courseCode,
                    )
                    .toList(),
              ),
            ),
          ),
          child: GlassCard(
            padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 16),
            child: Row(
              children: [
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        tr(courseName),
                        style: GoogleFonts.spaceGrotesk(
                          fontSize: 12,
                          fontWeight: FontWeight.bold,
                          color: Theme.of(context).brightness == Brightness.dark
                              ? Colors.white
                              : const Color(0xFF1E293B),
                        ),
                      ),
                      const SizedBox(height: 3),
                      Text(
                        tr(courseCode),
                        style: GoogleFonts.inter(
                          fontSize: 10,
                          fontWeight: FontWeight.w700,
                          color: const Color(0xFF2563EB),
                        ),
                      ),
                    ],
                  ),
                ),
                const SizedBox(width: 12),
                _buildCircularPercentage(percentage),
                const SizedBox(width: 7),
                const Icon(
                  Icons.chevron_right_rounded,
                  color: Color(0xFF94A3B8),
                  size: 20,
                ),
              ],
            ),
          ),
        );
      },
    );
  }

  Widget _buildFilterChip(String label, int index) {
    final isSelected = _attendanceFilterIndex == index;
    return InkWell(
      onTap: () => setState(() => _attendanceFilterIndex = index),
      borderRadius: BorderRadius.circular(12),
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 5),
        decoration: BoxDecoration(
          color: isSelected ? const Color(0xFF2563EB) : const Color(0xFFEFF6FF),
          borderRadius: BorderRadius.circular(12),
          border: Border.all(
            color: isSelected
                ? const Color(0xFF2563EB)
                : const Color(0xFFBFDBFE).withValues(alpha: 0.5),
          ),
        ),
        child: Text(
          tr(label),
          style: GoogleFonts.inter(
            fontSize: 9,
            fontWeight: FontWeight.bold,
            color: isSelected ? Colors.white : const Color(0xFF2563EB),
          ),
        ),
      ),
    );
  }

  int min(int a, int b) => a < b ? a : b;
}

class _LiveDetailChip extends StatelessWidget {
  final IconData icon;
  final String label;

  const _LiveDetailChip({required this.icon, required this.label});

  @override
  Widget build(BuildContext context) {
    final dark = Theme.of(context).brightness == Brightness.dark;
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 9, vertical: 6),
      decoration: BoxDecoration(
        color: dark ? const Color(0xFF222222) : const Color(0xFFF8FAFC),
        borderRadius: BorderRadius.circular(10),
        border: Border.all(
          color: dark ? const Color(0xFF333333) : const Color(0xFFE2E8F0),
        ),
      ),
      child: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          Icon(icon, size: 13, color: const Color(0xFF2563EB)),
          const SizedBox(width: 5),
          Text(
            tr(label),
            style: GoogleFonts.inter(
              fontSize: 9,
              fontWeight: FontWeight.w700,
              color: dark ? const Color(0xFFE2E8F0) : const Color(0xFF475569),
            ),
          ),
        ],
      ),
    );
  }
}

class _CurrentTime extends StatefulWidget {
  const _CurrentTime();

  @override
  State<_CurrentTime> createState() => _CurrentTimeState();
}

class _CurrentTimeState extends State<_CurrentTime> {
  late Timer _timer;

  @override
  void initState() {
    super.initState();
    _timer = Timer.periodic(const Duration(seconds: 1), (_) {
      if (mounted) setState(() {});
    });
  }

  @override
  void dispose() {
    _timer.cancel();
    super.dispose();
  }

  String _format(DateTime time) {
    final hour = time.hour == 0
        ? 12
        : time.hour > 12
        ? time.hour - 12
        : time.hour;
    final period = time.hour >= 12 ? 'PM' : 'AM';
    return '${hour.toString().padLeft(2, '0')}:'
        '${time.minute.toString().padLeft(2, '0')}:'
        '${time.second.toString().padLeft(2, '0')} $period';
  }

  @override
  Widget build(BuildContext context) {
    final dark = Theme.of(context).brightness == Brightness.dark;
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 10),
      decoration: BoxDecoration(
        color: const Color(0xFF2563EB).withValues(alpha: dark ? .13 : .06),
        borderRadius: BorderRadius.circular(13),
        border: Border.all(
          color: const Color(0xFF2563EB).withValues(alpha: .14),
        ),
      ),
      child: Row(
        mainAxisAlignment: MainAxisAlignment.center,
        children: [
          const Icon(
            Icons.access_time_rounded,
            color: Color(0xFF2563EB),
            size: 16,
          ),
          const SizedBox(width: 7),
          Text(
            tr('Now'),
            style: GoogleFonts.inter(
              fontSize: 11,
              fontWeight: FontWeight.w600,
              color: const Color(0xFF64748B),
            ),
          ),
          const SizedBox(width: 7),
          Text(
            tr(_format(ApiConfig.now)),
            style: GoogleFonts.spaceGrotesk(
              fontSize: 17,
              fontWeight: FontWeight.w800,
              color: const Color(0xFF2563EB),
            ),
          ),
        ],
      ),
    );
  }
}

class _LiveCountdown extends StatefulWidget {
  final String? startTime;
  final String? endTime;

  const _LiveCountdown({required this.startTime, required this.endTime});

  @override
  State<_LiveCountdown> createState() => _LiveCountdownState();
}

class _LiveCountdownState extends State<_LiveCountdown> {
  late Timer _timer;

  @override
  void initState() {
    super.initState();
    _timer = Timer.periodic(const Duration(seconds: 1), (_) {
      if (mounted) setState(() {});
    });
  }

  @override
  void dispose() {
    _timer.cancel();
    super.dispose();
  }

  DateTime? _parse(String? value) {
    if (value == null) return null;
    final parts = value.split(':');
    if (parts.length < 2) return null;
    final hour = int.tryParse(parts[0]);
    final minute = int.tryParse(parts[1]);
    if (hour == null || minute == null) return null;
    final now = ApiConfig.now;
    return DateTime.utc(now.year, now.month, now.day, hour, minute);
  }

  String _duration(Duration value) {
    final seconds = value.inSeconds.clamp(0, 86400);
    final hours = seconds ~/ 3600;
    final minutes = (seconds % 3600) ~/ 60;
    final remainingSeconds = seconds % 60;
    return hours > 0
        ? tr('{h}h {m}m', {'h': hours, 'm': minutes})
        : '${minutes}m ${remainingSeconds.toString().padLeft(2, '0')}s';
  }

  @override
  Widget build(BuildContext context) {
    final start = _parse(widget.startTime);
    final end = _parse(widget.endTime);
    final now = ApiConfig.now;
    final active =
        start != null &&
        end != null &&
        !now.isBefore(start) &&
        now.isBefore(end);
    final upcoming = start != null && now.isBefore(start);
    final color = active ? const Color(0xFF2563EB) : const Color(0xFF64748B);
    final label = upcoming
        ? tr('Starts in {time}', {'time': _duration(start.difference(now))})
        : active
        ? tr('Ends in {time}', {'time': _duration(end.difference(now))})
        : 'Class ended';
    return AnimatedContainer(
      duration: const Duration(milliseconds: 250),
      padding: const EdgeInsets.symmetric(horizontal: 13, vertical: 11),
      decoration: BoxDecoration(
        color: color.withValues(alpha: .08),
        borderRadius: BorderRadius.circular(13),
        border: Border.all(color: color.withValues(alpha: .18)),
      ),
      child: Row(
        mainAxisAlignment: MainAxisAlignment.center,
        children: [
          Icon(
            active ? Icons.radio_button_checked_rounded : Icons.timer_outlined,
            color: color,
            size: 17,
          ),
          const SizedBox(width: 7),
          Text(
            tr(label),
            style: GoogleFonts.spaceGrotesk(
              fontSize: 14,
              fontWeight: FontWeight.w800,
              color: color,
            ),
          ),
        ],
      ),
    );
  }
}
