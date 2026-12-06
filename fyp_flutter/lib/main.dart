import 'services/student_errors.dart';
// ignore_for_file: deprecated_member_use, use_build_context_synchronously
import 'i18n/tr.dart';
import 'dart:async';
import 'dart:convert';
import 'dart:ui' as ui;
import 'package:flutter/material.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/rendering.dart';
import 'package:flutter_localizations/flutter_localizations.dart';
import 'package:google_fonts/google_fonts.dart';
import 'package:http/http.dart' as http;
import 'package:shared_preferences/shared_preferences.dart';

import 'services/network_info_service.dart';
import 'services/local_cache_service.dart';
import 'services/device_name_service.dart';
import 'services/attendance_parity.dart';
import 'widgets/check_in_success_dialog.dart';
import 'widgets/saving_indicator.dart';
import 'services/save_activity.dart';
import 'widgets/auth_transition_overlay.dart';
import 'services/offline_checkin_sync.dart';
import 'services/server_discovery_service.dart';
import 'services/user_service.dart';
import 'services/account_security.dart';
import 'services/mobile_push.dart';
import 'services/day_cycle.dart';
import 'screens/system/notifications_screen.dart';
import 'config/app_config.dart';
import 'widgets/aurora_background.dart';
import 'screens/security/login_screen.dart';
import 'screens/student/student_dashboard_screen.dart';
import 'screens/staff/staff_dashboard_screen.dart';
import 'screens/student/face_scanner_screen.dart';
import 'screens/student/face_registration_required.dart';
import 'screens/system/home_screen.dart';
import 'screens/system/settings_screen.dart';
import 'widgets/shimmer_loading.dart';
import 'widgets/startup_intro.dart';
import 'widgets/recovery_email_dialog.dart';
import 'widgets/mobile_theme.dart';
import 'widgets/offline_queue_sheet.dart';
import 'i18n/app_localizations.dart';

Future<void> main() async {
  // Every package:http request goes through SaveTrackingClient, so a save shows "Saving…" the moment it starts. The binding
  // starts inside the same zone, so taps, and the requests they send, run in it too.
  await http.runWithClient(() async {
    WidgetsFlutterBinding.ensureInitialized();
    await MobilePush.initialize();
    runApp(const MainApp());
  }, () => SaveTrackingClient(http.Client()));
}

class MainApp extends StatefulWidget {
  const MainApp({super.key});

  static MainAppState of(BuildContext context) {
    return context.findAncestorStateOfType<MainAppState>()!;
  }

  @override
  State<MainApp> createState() => MainAppState();
}

class MainAppState extends State<MainApp> with SingleTickerProviderStateMixin {
  ThemeMode _themeMode = ThemeMode.light;
  // 'light', 'dark', 'system' or 'cycle' (Day/Night: light by day, dark at night, by campus time like the web sky).
  String _themePreference = 'light';
  Timer? _cycleTimer;
  final GlobalKey _screenKey = GlobalKey();
  ui.Image? _fadeFrom;
  late final AnimationController
  _fade; // made in initState: a lazy one would first be built inside dispose()

  String get themePreference => _themePreference;
  String _languageCode = 'en';
  Map<String, dynamic> _translations = const {
    'en': {
      'common': {
        'dashboard': 'Dashboard',
        'timetable': 'Timetable',
        'attendance': 'Attendance',
        'settings': 'Settings',
        'logout': 'Sign Out',
        'save': 'Save Preferences',
        'cancel': 'Cancel',
        'search': 'Search language or region...',
        'language': 'Language & Locale',
        'theme': 'Appearance Theme',
        'notifications': 'Notifications',
        'security': 'Security & Biometrics',
      },
    },
  };

  static final ThemeData _lightThemeData = mobileTheme(
    ThemeData(
      useMaterial3: true,
      brightness: Brightness.light,
      colorScheme: ColorScheme.fromSeed(
        seedColor: const Color(0xFF2563EB),
        primary: const Color(0xFF2563EB),
        brightness: Brightness.light,
      ),
      textTheme: GoogleFonts.interTextTheme(ThemeData.light().textTheme),
    ),
  );

  static final ThemeData _darkThemeData = mobileTheme(
    ThemeData(
      useMaterial3: true,
      brightness: Brightness.dark,
      // The web's dark theme greys (--theme-bg #181818, surface #222222, elevated #2d2d2d, border #333333, secondary text #a0a0a0).
      // A blue seed alone tints every Material surface navy, so the neutral roles are set explicitly and elevation adds no blue tint.
      scaffoldBackgroundColor: const Color(0xFF181818),
      colorScheme:
          ColorScheme.fromSeed(
            seedColor: const Color(0xFF2563EB),
            primary: const Color(0xFF2563EB),
            brightness: Brightness.dark,
          ).copyWith(
            onPrimary: Colors
                .white, // primary is the brand blue #2563EB, which needs white text (the seed's dark default is navy)
            surface: const Color(0xFF222222),
            surfaceDim: const Color(0xFF181818),
            surfaceBright: const Color(0xFF333333),
            surfaceContainerLowest: const Color(0xFF181818),
            surfaceContainerLow: const Color(0xFF1E1E1E),
            surfaceContainer: const Color(0xFF222222),
            surfaceContainerHigh: const Color(0xFF2D2D2D),
            surfaceContainerHighest: const Color(0xFF333333),
            onSurface: Colors.white,
            onSurfaceVariant: const Color(0xFFA0A0A0),
            outline: const Color(0xFF4A4A4A),
            outlineVariant: const Color(0xFF333333),
            secondaryContainer: const Color(0xFF2D2D2D),
            onSecondaryContainer: Colors.white,
            surfaceTint: Colors.transparent,
          ),
      textTheme: GoogleFonts.interTextTheme(ThemeData.dark().textTheme),
    ),
  );

  @override
  void initState() {
    super.initState();
    _fade = AnimationController(vsync: this);
    _loadThemeMode();
    _loadFontSize();
    _loadLanguage();
  }

  Future<void> _loadThemeMode() async {
    try {
      final prefs = await SharedPreferences.getInstance();
      if (mounted) {
        _applyThemePreference(
          prefs.getString('theme_mode') ?? 'light',
          animate: false,
        );
      }
    } catch (e) {
      debugPrint("Failed to load theme mode: $e");
    }
  }

  static ThemeMode _modeFor(String preference) => switch (preference) {
    'dark' => ThemeMode.dark,
    'system' => ThemeMode.system,
    'cycle' => skyAt(campusHour()).isDark ? ThemeMode.dark : ThemeMode.light,
    _ => ThemeMode.light,
  };

  void _applyThemePreference(
    String preference, {
    bool animate = true,
    Duration fade = const Duration(milliseconds: 450),
  }) {
    final cycle = preference == 'cycle';
    dayCycleOn.value = cycle;
    _cycleTimer?.cancel();
    // While Day/Night is on, look at the clock each half minute; the theme turns at dusk and dawn with a slow cross-fade.
    if (cycle) {
      _cycleTimer = Timer.periodic(
        const Duration(seconds: 30),
        (_) => _checkCycle(),
      );
    }
    final mode = _modeFor(preference);
    if (preference == _themePreference && mode == _themeMode) return;
    _switchTheme(
      () {
        _themePreference = preference;
        _themeMode = mode;
      },
      animate: animate,
      fade: fade,
    );
  }

  void _checkCycle() {
    if (!mounted || _themePreference != 'cycle') return;
    final mode = _modeFor('cycle');
    if (mode != _themeMode) {
      _switchTheme(
        () => _themeMode = mode,
        fade: const Duration(milliseconds: 1400),
      );
    }
  }

  /// Changes the theme in one frame, then fades a still picture of the old look away over the new one. Only that picture
  /// animates, so the switch is smooth without rebuilding the app for every frame of the fade (which is what caused lag).
  void _switchTheme(
    VoidCallback change, {
    bool animate = true,
    Duration fade = const Duration(milliseconds: 450),
  }) {
    ui.Image? before;
    final boundary = _screenKey.currentContext?.findRenderObject();
    final reduceMotion = WidgetsBinding
        .instance
        .platformDispatcher
        .accessibilityFeatures
        .disableAnimations;
    if (animate &&
        !reduceMotion &&
        boundary is RenderRepaintBoundary &&
        boundary.hasSize) {
      try {
        before = boundary.toImageSync(
          pixelRatio: View.of(context).devicePixelRatio,
        );
      } catch (_) {
        before = null; // no picture (not painted yet): switch without the fade
      }
    }
    setState(() {
      change();
      _fadeFrom?.dispose();
      _fadeFrom = before;
    });
    if (before == null) return;
    _fade.duration = fade;
    _fade.forward(from: 0).whenComplete(() {
      if (!mounted || _fadeFrom != before) return;
      setState(() {
        _fadeFrom?.dispose();
        _fadeFrom = null;
      });
    });
  }

  /// The Font Size setting: 'small', 'medium' or 'large', the same steps as the web (14 / 16 / 18 px).
  String _fontSize = 'medium';
  static double fontScaleFor(String size) => switch (size) {
    'small' => .875,
    'large' => 1.125,
    _ => 1.0,
  };

  Future<void> _loadFontSize() async {
    final prefs = await SharedPreferences.getInstance();
    if (mounted) {
      setState(() => _fontSize = prefs.getString('font_size') ?? 'medium');
    }
  }

  /// Settings calls this; every screen's text resizes at once.
  Future<void> updateFontSize(String size) async {
    setState(() => _fontSize = size);
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString('font_size', size);
  }

  /// Settings calls this with 'light', 'dark', 'system' or 'cycle'.
  Future<void> updateThemePreference(String preference) async {
    _applyThemePreference(preference);
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.setString('theme_mode', preference);
    } catch (e) {
      debugPrint("Failed to save theme mode: $e");
    }
  }

  @override
  void dispose() {
    _cycleTimer?.cancel();
    _fade.dispose();
    _fadeFrom?.dispose();
    super.dispose();
  }

  /// The languages the app's own text is translated into (the same list as Settings).
  static const supportedLanguages = [
    'en',
    'ms',
    'zh',
    'ta',
    'ja',
    'ko',
    'es',
    'fr',
    'de',
    'ar',
  ];

  void _setLanguage(String code) {
    final normalised = code == 'zh_CN' || code == 'zh_TW' ? 'zh' : code;
    _languageCode = supportedLanguages.contains(normalised) ? normalised : 'en';
    AppLanguage.code = _languageCode;
  }

  /// Redraws every screen already built (including ones under the current page) in the new language, in place.
  void _redrawInNewLanguage() {
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (mounted) AppLanguage.rebuildAll(context);
    });
  }

  Future<void> _loadLanguage() async {
    try {
      final prefs = await SharedPreferences.getInstance();
      if (!mounted) return;
      // Apply the saved language straight away; the server catalogue (older key-based labels) follows when it arrives.
      setState(() => _setLanguage(prefs.getString('language') ?? 'en'));
      _redrawInNewLanguage();
      await _refreshCatalogue();
    } catch (e) {
      debugPrint('Failed to load app language: $e');
    }
  }

  Future<void> _refreshCatalogue() async {
    final catalogue = await UserService.fetchSystemLanguages();
    final remoteTranslations = catalogue?['translations'];
    if (!mounted || remoteTranslations is! Map) return;
    setState(
      () => _translations = Map<String, dynamic>.from(remoteTranslations),
    );
  }

  Future<void> updateLanguage(String languageCode) async {
    setState(() => _setLanguage(languageCode));
    _redrawInNewLanguage();
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString('language', _languageCode);
    await _refreshCatalogue();
  }

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: tr('Smart Attendance Portal'),
      debugShowCheckedModeBanner: false,
      locale: Locale(_languageCode),
      // Flutter's own words (date and time pickers, OK / Cancel, Back, Paste) in the same language.
      supportedLocales: [for (final code in supportedLanguages) Locale(code)],
      localizationsDelegates: GlobalMaterialLocalizations.delegates,
      theme: _lightThemeData,
      darkTheme: _darkThemeData,
      themeMode: _themeMode,
      // Switch in one frame: blending two themes rebuilt the whole app (every card blurring the live sky) on each frame and caused the lag.
      themeAnimationDuration: Duration.zero,
      builder: (context, child) {
        // The chosen size multiplies the phone's own text size, so accessibility scaling is kept.
        final media = MediaQuery.of(context);
        return MediaQuery(
          data: media.copyWith(
            textScaler: TextScaler.linear(
              media.textScaler.scale(1) * fontScaleFor(_fontSize),
            ),
          ),
          child: AppLocalizations(
            languageCode: _languageCode,
            translations: _translations,
            child: Directionality(
              textDirection: _languageCode == 'ar'
                  ? TextDirection.rtl
                  : TextDirection.ltr,
              child: Stack(
                children: [
                  RepaintBoundary(
                    key: _screenKey,
                    child: child ?? const AppRoot(),
                  ),
                  const Positioned(top: 0, left: 0, right: 0, child: SavingIndicator()),
                  if (_fadeFrom != null)
                    Positioned.fill(
                      child: IgnorePointer(
                        child: FadeTransition(
                          opacity: ReverseAnimation(
                            CurvedAnimation(
                              parent: _fade,
                              curve: Curves.easeInOut,
                            ),
                          ),
                          child: RawImage(image: _fadeFrom, fit: BoxFit.fill),
                        ),
                      ),
                    ),
                ],
              ),
            ),
          ),
        );
      },
      home: const StartupIntro(child: AppRoot()),
    );
  }
}

// -----------------------------------------------------------------
// CONFIGURATION: Dynamic API Base URL
// -----------------------------------------------------------------
class ApiConfig {
  // Backend API base URL, injected at build time via --dart-define-from-file.
  // API_BASE_URL          -> used as-is (real device / adb-reverse tunnel).
  // EMULATOR_API_BASE_URL -> used on an emulator when the tunnel is OFF.
  static String baseUrl = AppConfig.apiBaseUrl;
  static String emulatorBaseUrl = AppConfig.emulatorApiBaseUrl;
  static String? customUrl;
  static String? _integrationTestServer;

  @visibleForTesting
  static void pinIntegrationTestServer(String expected) {
    final uri = Uri.tryParse(expected);
    if (uri == null || uri.scheme != 'http' ||
        !{'127.0.0.1', '10.0.2.2'}.contains(uri.host) ||
        !uri.hasPort || expected != 'http://${uri.host}:${uri.port}' ||
        const String.fromEnvironment('API_BASE_URL') != expected ||
        const String.fromEnvironment('EMULATOR_API_BASE_URL') != expected) {
      throw StateError('Android QA requires both API URLs to match the isolated local test server.');
    }
    _integrationTestServer = expected;
  }

  // true  = tunnel active: use baseUrl (localhost) on every device.
  // false = no tunnel: rewrite to the emulator URL on Android.
  static bool useAdbReverse = true;

  // Global time offset to align with the server clock
  static Duration serverOffset = Duration.zero;

  // Campus timezone offset is UTC+8 (Asia/Kuala_Lumpur)
  static const Duration campusTimezoneOffset = Duration(hours: 8);

  // Server-aligned campus wall-clock time getter (Asia/Kuala_Lumpur GMT+8)
  static DateTime get now {
    final utcNow = DateTime.now().toUtc().add(serverOffset);
    return utcNow.add(campusTimezoneOffset);
  }

  static String getEffectiveUrl() {
    if (_integrationTestServer != null) return _integrationTestServer!;
    // 1. Flutter Web -> ALWAYS use Production Railway HTTPS Backend
    if (kIsWeb) {
      if (customUrl != null &&
          customUrl!.trim().isNotEmpty &&
          customUrl!.trim().startsWith('https://')) {
        String url = customUrl!.trim();
        if (url.endsWith('/')) url = url.substring(0, url.length - 1);
        return url;
      }
      return AppConfig.productionApiUrl;
    }

    // 2. Custom URL explicitly set via settings or discovery
    if (customUrl != null && customUrl!.trim().isNotEmpty) {
      String url = customUrl!.trim();
      if (url.endsWith('/')) url = url.substring(0, url.length - 1);
      return url;
    }

    // 3. Android Emulator without adb-reverse tunnel
    if (!useAdbReverse && defaultTargetPlatform == TargetPlatform.android) {
      return AppConfig.emulatorApiUrl;
    }

    // 4. Default Production / Desktop
    return AppConfig.productionApiUrl;
  }
}

// -----------------------------------------------------------------
// ROOT APP STATE CONTROL
// -----------------------------------------------------------------
class AppRoot extends StatefulWidget {
  const AppRoot({super.key});

  @override
  State<AppRoot> createState() => _AppRootState();
}

class _AppRootState extends State<AppRoot> with WidgetsBindingObserver {
  String _studentUserId = "";
  int _studentGeneration = 0;
  Timer? _offlineTimer;
  bool _checkingSessions = false;
  bool _offlineBusy = false;
  List<Map<String, Object?>> _offlineRows = [];
  int selectedTab = 0; // 0: Home, 1: Student Portal, 2: Staff Portal

  String studentAuthToken = "";
  String staffAuthToken = "";
  bool isSyncing = false;
  bool _initializingApp = true;
  // The portal being signed in to ('student' / 'staff'), so its sign-in shows that portal's skeleton even when the
  // other portal is already signed in (the old check hid the skeleton as soon as either account was signed in).
  String? _signingInPortal;
  // The web-style sign-in / sign-out cover; null when hidden.
  AuthCover? _authCover;
  bool _coverSigningIn = true;
  // Each sign-in or sign-out gets a number; one the user has given up on (Back to sign in) can no longer change anything.
  int _loginAttempt = 0;
  int _signOutAttempt = 0;
  bool _signingOutStudent = false;
  // The last sign-in error per portal, shown on that portal's login card until the next try or until dismissed.
  final Map<String, String> _loginErrors = {};

  /// A login page is busy only while it is signing in itself, or while the app starts and nobody is signed in.
  /// The shared isSyncing flag is also set by the other portal's background refresh, which must not lock this form.
  bool _portalBusy(String portal) =>
      _signingInPortal == portal ||
      (_signingInPortal == null &&
          _initializingApp &&
          !isStudentLoggedIn &&
          !isStaffLoggedIn);
  bool isDatabaseOffline = false;

  // Student State
  bool isStudentLoggedIn = false;
  int studentId = 0;
  String studentName = "";
  String studentCode = "";
  String studentEmail = "";
  bool isFaceRegistered = false;
  String? _faceRegistrationVersion;
  int _faceStatusGeneration = 0;
  bool _registeringFace = false;
  bool _savingFace = false;
  bool _faceRegistrationPending = false;
  bool _confirmingFaceRegistration = false;
  final Set<String> _attendanceInFlight = {};
  final Set<String> _submittedAttendanceChallenges = {};
  bool isCheckedInToday = false;
  List<Map<String, dynamic>> attendanceHistory = [];
  List<Map<String, dynamic>> studentSchedule = [];
  List<Map<String, dynamic>> studentAnnouncements = [];
  List<Map<String, dynamic>> publicAnnouncements = [];

  // Staff State
  bool isStaffLoggedIn = false;
  int staffId = 0;
  String staffName = "";
  String staffCode = "";
  String staffEmail = "";
  String staffRole = "Staff";

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _offlineTimer = Timer.periodic(const Duration(seconds: 20), (_) {
      if (WidgetsBinding.instance.lifecycleState == AppLifecycleState.resumed) {
        unawaited(_syncOffline());
        unawaited(_checkSessions());
      }
    });
    _initApp();
    AccountSecurity.endedToken.addListener(_sessionEnded);
    MobilePush.onOpen = (notifications, token) {
      if (!mounted || (token != studentAuthToken && token != staffAuthToken)) {
        return;
      }
      Navigator.push(
        context,
        MaterialPageRoute(
          builder: (_) => NotificationsScreen(
            authToken: token,
            apiBaseUrl: ApiConfig.getEffectiveUrl(),
            initialNotifications: notifications,
          ),
        ),
      );
    };
  }

  @override
  void dispose() {
    _offlineTimer?.cancel();
    MobilePush.onOpen = null;
    AccountSecurity.endedToken.removeListener(_sessionEnded);
    WidgetsBinding.instance.removeObserver(this);
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed) {
      unawaited(_syncOffline());
      unawaited(_checkSessions());
    }
  }

  void _sessionEnded() {
    final token = AccountSecurity.endedToken.value;
    if (!mounted || token.isEmpty) return;
    if (token == studentAuthToken) {
      handleStudentLogout();
    } else if (token == staffAuthToken) {
      handleStaffLogout();
    } else {
      return;
    }
    Navigator.of(context).popUntil((route) => route.isFirst);
  }

  Future<void> _checkSessions() async {
    if (_checkingSessions) return;
    _checkingSessions = true;
    try {
      for (final token in [
        studentAuthToken,
        staffAuthToken,
      ].where((value) => value.isNotEmpty).toList()) {
        final response = await http
            .get(
              Uri.parse('${ApiConfig.getEffectiveUrl()}/auth/me'),
              headers: {'Authorization': 'Bearer $token'},
            )
            .timeout(const Duration(seconds: 12));
        if (!mounted) continue;
        if (response.statusCode == 200 && token == studentAuthToken) {
          try {
            if (!_savingFace && !_confirmingFaceRegistration) {
              await refreshStudentFaceStatus();
            }
          } catch (_) {}
        }
        if (![401, 403].contains(response.statusCode)) continue;
        if (token == studentAuthToken) {
          handleStudentLogout();
        } else if (token == staffAuthToken) {
          handleStaffLogout();
        } else {
          continue;
        }
        Navigator.of(context).popUntil((route) => route.isFirst);
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(
            content: Text(tr('Your session ended. Please sign in again.')),
          ),
        );
      }
    } catch (_) {
      /* Offline does not falsely suspend an account. */
    } finally {
      _checkingSessions = false;
    }
  }

  void _selectPortal(int index) {
    setState(() => selectedTab = index);
    if (index == 1 && _faceRegistrationPending && !_savingFace && !_confirmingFaceRegistration) {
      unawaited(refreshStudentFaceStatus().catchError((Object _) {}));
    }
    final token = index == 2 ? staffAuthToken : studentAuthToken;
    if (token.isNotEmpty) {
      unawaited(MobilePush.bind(token, ApiConfig.getEffectiveUrl()));
    }
  }

  void _openSettings() {
    final staff =
        selectedTab == 2 ||
        (studentAuthToken.isEmpty && staffAuthToken.isNotEmpty);
    Navigator.push(
      context,
      MaterialPageRoute(
        builder: (_) => SettingsScreen(
          canSelfTest: !staff && isStudentLoggedIn && isFaceRegistered,
          authToken: staff ? staffAuthToken : studentAuthToken,
          apiBaseUrl: ApiConfig.getEffectiveUrl(),
        ),
      ),
    );
  }

  Future<void>? _offlineSync;

  /// One sync at a time. A second caller (Retry while the 20 s timer is already syncing) waits for the running sync and then
  /// sees its result, instead of returning at once as if nothing happened.
  Future<void> _syncOffline() => _offlineSync ??= _sendOffline().whenComplete(() => _offlineSync = null);

  Future<void> _sendOffline() async {
    if (!mounted || !isStudentLoggedIn || _studentUserId.isEmpty || kIsWeb) {
      return;
    }
    setState(() => _offlineBusy = true);
    final owner = _studentUserId,
        token = studentAuthToken,
        server = ApiConfig.getEffectiveUrl();
    bool current() =>
        mounted &&
        owner == _studentUserId &&
        token == studentAuthToken &&
        server == ApiConfig.getEffectiveUrl();
    final client = http.Client();
    bool recorded = false;
    try {
      final rows = await LocalCacheService.pendingCheckIns(owner, server);
      if (current()) setState(() => _offlineRows = rows);
      for (final row in rows) {
        if (!current()) break;
        if (row['owner'] != owner ||
            !['pending', 'needs_review'].contains(row['status'])) {
          continue;
        }
        final result = await syncOfflineCheckIn(
          client: client,
          server: server,
          token: token,
          row: row,
          stillCurrent: current,
          networkFacts: () async =>
              (await NetworkInfoService.collect()).toPayload(),
        );
        await LocalCacheService.updateCheckIn(
          row['id'] as int,
          owner,
          result.status,
          result.message,
        );
        recorded = recorded || result.status == 'synced';
        if (result.status == 'pending') break;
      }
      final updated = await LocalCacheService.pendingCheckIns(owner, server);
      if (current()) setState(() => _offlineRows = updated);
    } catch (e) {
      debugPrint('Offline check-in processing deferred: ${e.runtimeType}');
    } finally {
      client.close();
      if (mounted) setState(() => _offlineBusy = false); // with setState, so the bar's spinner never stays on
    }
    if (recorded && current() && !isSyncing) unawaited(syncData(context));
  }

  String _offlineLabel(Map<String, Object?> row) {
    return offlineStatus(row['status']);
  }

  Future<void> _initApp() async {
    setState(() => isSyncing = true);
    // LAN discovery only makes sense when the configured backend is itself on the
    // LAN (local dev against uvicorn). Once API_BASE_URL is a public HTTPS host,
    // discovery would scan 254 LAN IPs on port 443 over plain HTTP, find nothing,
    // and — worse — a stale cached custom_api_url would keep overriding it,
    // because customUrl wins over productionApiUrl in getEffectiveUrl().
    if (ApiConfig._integrationTestServer != null) {
      ApiConfig.customUrl = ApiConfig._integrationTestServer;
    } else if (!kIsWeb && !AppConfig.isRemoteBackend) {
      try {
        final prefs = await SharedPreferences.getInstance();
        final savedCustomUrl = prefs.getString('custom_api_url');

        // 1. Try saved/cached URL first if exists
        if (savedCustomUrl != null && savedCustomUrl.isNotEmpty) {
          final isAlive = await ServerDiscoveryService.checkUrl(savedCustomUrl);
          if (isAlive) {
            ApiConfig.customUrl = savedCustomUrl;
            debugPrint("Using working cached API Server: $savedCustomUrl");
          } else {
            // If cached URL is dead, run discovery
            debugPrint(
              "Cached API Server is unreachable. Initiating auto-discovery...",
            );
            final discovered = await ServerDiscoveryService.discoverServer();
            if (discovered != null) {
              ApiConfig.customUrl = discovered;
              await prefs.setString('custom_api_url', discovered);
            } else {
              ApiConfig.customUrl = null;
            }
          }
        } else {
          // 2. No cached URL, perform auto-discovery
          debugPrint("No cached server address. Initiating auto-discovery...");
          final discovered = await ServerDiscoveryService.discoverServer();
          if (discovered != null) {
            ApiConfig.customUrl = discovered;
            await prefs.setString('custom_api_url', discovered);
          } else {
            ApiConfig.customUrl = null;
          }
        }
      } catch (e) {
        debugPrint("Server auto-discovery/init failed: $e");
      }
    } else if (!kIsWeb) {
      // Drop any URL discovered by an older build. It is inert now, but it would
      // come back to life (and win) if this app were ever pointed at a LAN
      // backend again.
      try {
        final prefs = await SharedPreferences.getInstance();
        await prefs.remove('custom_api_url');
      } catch (_) {}
      ApiConfig.customUrl = null;
      debugPrint(
        "Remote backend configured (${AppConfig.productionApiUrl}); skipping LAN discovery.",
      );
    }

    try {
      await syncClock();
    } catch (_) {}
    try {
      await fetchPublicAnnouncements();
    } catch (_) {}

    setState(() {
      isSyncing = false;
      _initializingApp = false;
    });
  }

  Future<void> syncClock() async {
    await _performClockSync(retries: 2);
  }

  Future<void> _performClockSync({int retries = 5}) async {
    try {
      final effectiveUrl = ApiConfig.getEffectiveUrl();
      final serverTimeRes = await http
          .get(
            Uri.parse('$effectiveUrl/auth/server-time'),
            headers: {'Content-Type': 'application/json'},
          )
          .timeout(const Duration(seconds: 5));
      if (serverTimeRes.statusCode == 200) {
        final serverTimeStr = jsonDecode(serverTimeRes.body)['server_time'];
        final serverTime = DateTime.parse(serverTimeStr).toLocal();
        final localTime = DateTime.now();
        ApiConfig.serverOffset = serverTime.difference(localTime);
        debugPrint(
          "Synced server time offset: ${ApiConfig.serverOffset.inMilliseconds} ms",
        );
        if (mounted) setState(() {});
      }
    } catch (e) {
      debugPrint("Clock sync failed ($retries retries left): $e");

      // Fallback from localhost (adb reverse) to emulator host alias (10.0.2.2) if on Android and initial connection fails.
      if (!kIsWeb &&
          ApiConfig.useAdbReverse &&
          defaultTargetPlatform == TargetPlatform.android) {
        debugPrint(
          "Android connection failed, switching adb-reverse tunnel off to use 10.0.2.2.",
        );
        ApiConfig.useAdbReverse = false;
      }

      if (retries > 0 && mounted) {
        await Future.delayed(const Duration(seconds: 2));
        if (mounted) {
          await _performClockSync(retries: retries - 1);
        }
      }
    }
  }

  // -------------------------------------------------------------------
  // Authenticated HTTP helpers. Every mobile read/write goes through the
  // FastAPI backend (no direct DB), sending the JWT as a Bearer token.
  // -------------------------------------------------------------------
  final Map<String, Future<http.Response>> _pendingApiGets = {};

  Future<http.Response> _apiGet(String path, BuildContext context) {
    final apiUrl = ApiConfig.getEffectiveUrl();
    final token = studentAuthToken;
    final key = jsonEncode([_studentGeneration, apiUrl, token, path]);
    final existing = _pendingApiGets[key];
    if (existing != null) return existing;
    final request = http
        .get(
          Uri.parse('$apiUrl$path'),
          headers: {
            'Content-Type': 'application/json',
            if (token.isNotEmpty) 'Authorization': 'Bearer $token',
          },
        )
        .timeout(const Duration(seconds: 12))
        .whenComplete(() {
          _pendingApiGets.remove(key);
        });
    _pendingApiGets[key] = request;
    return request;
  }

  /// Maps a backend/HTTP failure to a short, user-friendly message.
  String _friendlyError(Object e) {
    final msg = e.toString().replaceAll("Exception: ", "");
    if (e is TimeoutException) {
      return "The server took too long to respond. Check your connection and that the backend is running.";
    }
    if (msg.contains("SocketException") || msg.contains("Connection")) {
      return "Cannot reach the server. Make sure the backend is running and the API address is correct.";
    }
    return msg;
  }

  // Unified Multi-Portal Login Router (backend-only).
  Future<void> handleLogin(
    String emailOrId,
    String password,
    String portalType,
    BuildContext context,
  ) async {
    final attempt = ++_loginAttempt;
    setState(() {
      isSyncing = true;
      _signingInPortal = portalType;
      _coverSigningIn = true;
      _authCover = AuthCover.pending;
      _loginErrors.remove(portalType);
    });
    try {
      final String rawInput = emailOrId.trim();

      // Fetch stable device fingerprint for multi-device session binding, and the phone model for the signed-in devices list.
      final deviceId = await LocalCacheService.getOrCreateDeviceId();
      final deviceName = await DeviceNameService.name();

      // Authenticate via backend. Students sign in with their school email only; staff may use their staff ID.
      // The server returns the full profile, so the app never touches the DB directly.
      final apiUrl = ApiConfig.getEffectiveUrl();
      final http.Response response;
      try {
        response = await http
            .post(
              Uri.parse('$apiUrl/auth/login'),
              headers: {'Content-Type': 'application/json'},
              body: jsonEncode({
                'identifier': rawInput,
                'password': password,
                'device_id': deviceId,
                'device_name': ?deviceName,
                'portal': portalType,
              }),
            )
            // Under the cover's 10 s limit, so a slow server normally ends as an error on the login card.
            .timeout(const Duration(seconds: 9));
      } on TimeoutException {
        throw Exception(
          "The server took too long to respond. Check your connection and that the backend is running.",
        );
      } catch (_) {
        throw Exception(
          "Cannot reach the server. Make sure the backend is running and the API address is correct.",
        );
      }

      if (attempt != _loginAttempt) return;
      if (response.statusCode == 401) {
        throw Exception(_detailOf(response, 'Invalid email or password'));
      }
      if (response.statusCode != 200) {
        throw Exception(_detailOf(response, 'Login failed'));
      }

      var authData = jsonDecode(response.body);
      if (authData['requires_two_factor'] == true) {
        if (!context.mounted) return;
        // The code prompt needs the screen; the cover returns while the code is checked.
        setState(() => _authCover = null);
        final verified = await AccountSecurity.verifyLogin(
          context,
          apiUrl,
          authData['challenge_token'],
        );
        if (verified == null || attempt != _loginAttempt) return;
        setState(() => _authCover = AuthCover.pending);
        authData = verified;
      }
      final role = authData['role'] as String;
      if (portalType == 'student' && role != 'student') {
        throw Exception("This account is not a student account.");
      }
      if (portalType == 'staff' && role != 'lecturer' && role != 'admin') {
        throw Exception("This account is not a staff/admin account.");
      }

      final token = authData['access_token'] as String;
      final sId =
          int.tryParse(
            (authData['profile_id'] ?? authData['user_id']).toString(),
          ) ??
          0;
      final name =
          (authData['name'] ?? (portalType == 'student' ? 'Student' : 'Staff'))
              as String;
      final code = (authData['code'] ?? rawInput) as String;
      final resolvedEmail = (authData['email'] ?? rawInput) as String;
      final faceReg = (authData['is_face_registered'] ?? false) as bool;

      // Save state
      setState(() {
        if (portalType == 'student') {
          _studentGeneration++;
          _pendingApiGets.clear();
          attendanceHistory = [];
          studentSchedule = [];
          studentAnnouncements = [];
          isCheckedInToday = false;
          isDatabaseOffline = false;
          _studentUserId = authData['user_id']?.toString() ?? '';
          _offlineRows = [];
          studentAuthToken = token;
          studentId = sId;
          studentEmail = resolvedEmail;
          studentName = name;
          studentCode = code;
          isFaceRegistered = faceReg;
          _faceRegistrationVersion = null;
          _faceStatusGeneration++;
          _faceRegistrationPending = false;
          _registeringFace = false;
          _savingFace = false;
          _confirmingFaceRegistration = false;
          isStudentLoggedIn = true;
        } else {
          staffAuthToken = token;
          staffId = sId;
          staffEmail = resolvedEmail;
          staffName = name;
          staffCode = code;
          staffRole =
              (authData['staff_role'] ??
                      (authData['role'] == 'admin' ? 'Admin' : 'Staff'))
                  .toString()
                  .trim();
          if (staffRole.toLowerCase() == 'lecturer') staffRole = 'Lecturer';
          if (staffRole.toLowerCase() == 'admin') staffRole = 'Admin';
          if (staffRole.toLowerCase() == 'tutor') staffRole = 'Tutor';
          isStaffLoggedIn = true;
        }
        _authCover = AuthCover.done;
      });

      unawaited(MobilePush.bind(token, apiUrl));

      if (portalType == 'student') {
        // Authentication is complete: reveal the cached/empty dashboard now and
        // refresh its data in the background. A slow endpoint must not trap the
        // user behind the full-screen login skeleton.
        setState(() {
          isSyncing = false;
          _signingInPortal = null;
        });
        if (authData['recovery_email_verified'] != true) {
          await _setupRecoveryEmail(context, token);
        }
        if (!mounted || attempt != _loginAttempt || token != studentAuthToken) return;
        unawaited(syncData(context));
        unawaited(refreshStudentFaceStatus().catchError((Object _) {}));
      }
    } catch (e) {
      if (attempt != _loginAttempt || !mounted) return;
      // Back on the same portal, with what was typed still in the fields and the reason on the card.
      setState(() {
        _authCover = null;
        _loginErrors[portalType] = _friendlyError(e);
      });
    } finally {
      if (attempt == _loginAttempt && mounted) {
        setState(() {
          isSyncing = false;
          _signingInPortal = null;
          // A sign-in that stopped without an answer (2FA cancelled) leaves no cover behind.
          if (_coverSigningIn && _authCover == AuthCover.pending) _authCover = null;
        });
      }
    }
  }

  /// Back to sign in, after the cover waited 10 s: the attempt is abandoned (a late answer is ignored, so nobody is
  /// signed in behind the user's back) and the portal shows why, with the fields as they were.
  void _cancelSignIn() {
    final portal = _signingInPortal;
    _loginAttempt++;
    setState(() {
      _authCover = null;
      isSyncing = false;
      _signingInPortal = null;
      if (portal != null) {
        _loginErrors[portal] = 'Signing in took longer than 10 seconds, so it was stopped. Check your connection and try again.';
      }
    });
  }

  Future<void> _setupRecoveryEmail(BuildContext context, String token) =>
      showRecoveryEmailDialog(
        context,
        request: (email) => UserService.requestRecoveryEmail(email, token),
        verify: (code) => UserService.verifyRecoveryEmail(code, token),
      );

  /// Extract a backend error `detail` string, or fall back to [fallback].
  String _detailOf(http.Response r, String fallback) {
    try {
      return (jsonDecode(r.body)['detail'] ?? fallback) as String;
    } catch (_) {
      return fallback;
    }
  }

  Future<void> fetchPublicAnnouncements() async {
    try {
      final effectiveUrl = ApiConfig.getEffectiveUrl();
      final response = await http
          .get(
            Uri.parse('$effectiveUrl/public/announcements'),
            headers: {'Content-Type': 'application/json'},
          )
          .timeout(const Duration(seconds: 8));

      if (response.statusCode == 200) {
        final List<dynamic> raw = jsonDecode(response.body) as List<dynamic>;
        final List<Map<String, dynamic>> loaded = [];
        for (final item in raw) {
          loaded.add({
            'id': item['id'],
            'title': item['title'],
            'content': item['content'],
            'faculty': item['faculty'],
            'department': item['department'],
            'created_at': item['created_at'],
            'priority': item['priority'],
            'publisher': item['publisher'],
            'image_base64': item['image_base64'],
          });
        }
        if (mounted) {
          setState(() {
            publicAnnouncements = loaded;
          });
        }
      }
    } catch (e) {
      debugPrint("Failed to fetch public announcements: $e");
    }
  }

  List<Map<String, dynamic>> _mapStudentSchedule(List<dynamic> courses) {
    final schedule = <Map<String, dynamic>>[];
    for (final c in courses) {
      final day = c['schedule_day'] as String?;
      final start = c['schedule_start'] as String?;
      final end = c['schedule_end'] as String?;
      final room = c['schedule_room'] as String?;
      if (day == null || start == null || end == null) continue;

      schedule.add({
        'courseId': c['course_id'],
        'meetingId': c['id'],
        // The real timetable meeting, matched to the open class of exactly this slot.
        'meetingUuid': c['meeting_id'],
        'semester': c['semester'],
        'courseCode': c['course_code'] ?? 'Unknown',
        'courseName': c['course_name'] ?? 'Unknown',
        'group': c['role'] ?? 'Lecture',
        'classGroup': c['class_group'] ?? 'All',
        'day': day,
        'startTime': start,
        'endTime': end,
        'room': room,
        'lecturerName': c['lecturer_name'] ?? 'TBA',
        'attendanceRate': courseRate(c),
      });
    }

    const daysOrder = [
      'Monday',
      'Tuesday',
      'Wednesday',
      'Thursday',
      'Friday',
      'Saturday',
      'Sunday',
    ];
    schedule.sort((a, b) {
      final dayA = daysOrder.indexOf(a['day']);
      final dayB = daysOrder.indexOf(b['day']);
      if (dayA != dayB) return dayA.compareTo(dayB);
      return a['startTime'].compareTo(b['startTime']);
    });
    return schedule;
  }

  Future<List<Map<String, dynamic>>> refreshStudentTimetable({DateTime? onDate}) async {
    final owner = _studentUserId, token = studentAuthToken,
        server = ApiConfig.getEffectiveUrl();
    final generation = _studentGeneration;
    bool current() => mounted && isStudentLoggedIn &&
        owner == _studentUserId && token == studentAuthToken &&
        server == ApiConfig.getEffectiveUrl() && generation == _studentGeneration;
    final fallback = onDate == null ? studentSchedule : <Map<String, dynamic>>[];
    if (token.isEmpty || owner.isEmpty || !current()) return fallback;
    try {
      // A unique query and explicit no-cache headers prevent an old empty timetable
      // from being reused by the device, CDN, or reverse proxy after an admin edit.
      final apiUrl = server;
      final refreshKey = DateTime.now().millisecondsSinceEpoch;
      final response = await http
          .get(
            Uri.parse('$apiUrl/students/me/courses').replace(queryParameters: {
              'refresh': '$refreshKey',
              if (onDate != null) 'on_date': onDate.toIso8601String().split('T').first,
            }),
            headers: {
              'Content-Type': 'application/json',
              'Cache-Control': 'no-cache, no-store',
              'Pragma': 'no-cache',
              'Authorization': 'Bearer $token',
            },
          )
          .timeout(const Duration(seconds: 12));
      if (!current() || response.statusCode != 200) return fallback;

      final courses = jsonDecode(response.body) as List<dynamic>;
      final schedule = _mapStudentSchedule(courses);
      if (!current()) return fallback;
      if (onDate != null) return schedule;

      setState(() => studentSchedule = schedule);
      final prefs = await SharedPreferences.getInstance();
      if (!current()) return studentSchedule;
      await prefs.setString(LocalCacheService.cacheKey('cached_student_schedule', owner, server), jsonEncode(schedule));
      return current() ? schedule : studentSchedule;
    } catch (e) {
      debugPrint('Timetable refresh failed: $e');
      return fallback;
    }
  }

  Future<List<Map<String, dynamic>>> fetchStudentTimetableChanges(DateTime monday, String expectedToken) async {
    final owner = _studentUserId, token = studentAuthToken,
        server = ApiConfig.getEffectiveUrl(), generation = _studentGeneration;
    bool current() => mounted && isStudentLoggedIn && owner.isNotEmpty &&
        token.isNotEmpty && token == expectedToken && owner == _studentUserId && token == studentAuthToken &&
        server == ApiConfig.getEffectiveUrl() && generation == _studentGeneration;
    if (!current()) throw StateError('Student timetable scope expired');
    final uri = Uri.parse('$server/timetable/week-changes').replace(queryParameters: {
      'week_start': monday.toIso8601String().split('T').first,
    });
    final response = await http.get(uri, headers: {
      'Authorization': 'Bearer $token',
      'Cache-Control': 'no-cache, no-store',
    }).timeout(const Duration(seconds: 12));
    if (!current() || response.statusCode != 200) {
      throw StateError('Timetable changes unavailable');
    }
    return (jsonDecode(response.body) as List).cast<Map<String, dynamic>>();
  }

  // Load attendance history + today's check-in status + course timetable from backend.
  Future<void> refreshStudentAttendance() async {
    final owner = _studentUserId, token = studentAuthToken,
        server = ApiConfig.getEffectiveUrl();
    final generation = _studentGeneration;
    bool current() => mounted && isStudentLoggedIn &&
        owner == _studentUserId && token == studentAuthToken &&
        server == ApiConfig.getEffectiveUrl() && generation == _studentGeneration;
    if (token.isEmpty || owner.isEmpty || !current()) return;
    final response = await _apiGet('/students/me/attendance', context);
    if (!current() || response.statusCode != 200) {
      return;
    }
    final rows = jsonDecode(response.body) as List;
    final history = rows.map((r) => attendanceHistoryRow(r as Map, ApiConfig.now)).toList();
    final checkedIn = history.any((r) => r['status'] == 'Verified' && attendanceOnDate(r, ApiConfig.now));
    setState(() {
      attendanceHistory = history;
      isCheckedInToday = checkedIn;
    });
    if (current()) {
      await LocalCacheService.saveAttendanceCache(
        rows.map((row) => Map<String, dynamic>.from(row)).toList(),
        owner: owner, server: server,
      );
    }
  }

  Future<void> refreshStudentAnnouncements() async {
    final owner = _studentUserId, token = studentAuthToken,
        server = ApiConfig.getEffectiveUrl();
    final generation = _studentGeneration;
    bool current() => mounted && isStudentLoggedIn &&
        owner == _studentUserId && token == studentAuthToken &&
        server == ApiConfig.getEffectiveUrl() && generation == _studentGeneration;
    if (token.isEmpty || owner.isEmpty || !current()) return;
    final response = await _apiGet('/students/me/announcements', context);
    if (!current() || response.statusCode != 200) {
      return;
    }
    final notices = (jsonDecode(response.body) as List)
        .map((row) => Map<String, dynamic>.from(row))
        .toList();
    setState(() => studentAnnouncements = notices);
    final prefs = await SharedPreferences.getInstance();
    if (current()) {
      await prefs.setString(
        LocalCacheService.cacheKey('cached_student_announcements', owner, server),
        jsonEncode(notices),
      );
    }
  }

  Future<void> syncData(BuildContext context) async {
    final owner = _studentUserId, token = studentAuthToken,
        server = ApiConfig.getEffectiveUrl();
    final generation = _studentGeneration;
    bool current() => mounted && isStudentLoggedIn &&
        owner == _studentUserId && token == studentAuthToken &&
        server == ApiConfig.getEffectiveUrl() && generation == _studentGeneration;
    if (token.isEmpty || owner.isEmpty || !current()) return;
    await _syncOffline();
    if (!current()) return;
    final prefs = await SharedPreferences.getInstance();

    // 1. Try loading cached data first for instant user rendering
    final cachedHistory = await LocalCacheService.loadAttendanceCache(owner: owner, server: server);
    final cachedScheduleStr = prefs.getString(LocalCacheService.cacheKey('cached_student_schedule', owner, server));
    final cachedAnnouncementsStr = prefs.getString(
      LocalCacheService.cacheKey('cached_student_announcements', owner, server),
    );

    if (!current()) return;
    bool hasCachedData = false;

    if (cachedHistory.isNotEmpty ||
        cachedScheduleStr != null ||
        cachedAnnouncementsStr != null) {
      hasCachedData = true;
      final mappedHistory = cachedHistory.map((r) => attendanceHistoryRow(r, ApiConfig.now)).toList();
      final checkedIn = mappedHistory.any((r) => r['status'] == 'Verified' && attendanceOnDate(r, ApiConfig.now));

      // Load cached schedule/timetable
      List<Map<String, dynamic>> mappedSchedule = [];
      if (cachedScheduleStr != null) {
        try {
          final List<dynamic> decoded = jsonDecode(cachedScheduleStr);
          mappedSchedule = decoded
              .map((e) => Map<String, dynamic>.from(e as Map))
              .toList();
        } catch (_) {}
      }

      // Load cached announcements
      List<Map<String, dynamic>> mappedAnnouncements = [];
      if (cachedAnnouncementsStr != null) {
        try {
          final List<dynamic> decoded = jsonDecode(cachedAnnouncementsStr);
          mappedAnnouncements = decoded
              .map((e) => Map<String, dynamic>.from(e as Map))
              .toList();
        } catch (_) {}
      }

      setState(() {
        attendanceHistory = mappedHistory;
        isCheckedInToday = checkedIn;
        studentSchedule = mappedSchedule;
        studentAnnouncements = mappedAnnouncements;
      });
    }

    if (!current()) return;

    // Only show full screen overlay if there is absolutely no cached data
    if (!hasCachedData) {
      setState(() => isSyncing = true);
    }

    try {
      // Clock synchronization runs beside data requests so it does not delay rendering.
      final clockSync = () async {
        try {
          final serverTimeRes = await http
              .get(
                Uri.parse('$server/auth/server-time'),
                headers: {'Content-Type': 'application/json'},
              )
              .timeout(const Duration(seconds: 4));
          if (current() && serverTimeRes.statusCode == 200) {
            final serverTimeStr = jsonDecode(serverTimeRes.body)['server_time'];
            final serverUtc = DateTime.parse(serverTimeStr).toUtc();
            final localUtc = DateTime.now().toUtc();
            ApiConfig.serverOffset = serverUtc.difference(localUtc);
            debugPrint(
              "Synced server UTC time offset: ${ApiConfig.serverOffset.inMilliseconds} ms",
            );
          }
        } catch (e) {
          debugPrint("Warning: could not sync server offset clock: $e");
        }
      }();
      unawaited(clockSync);

      // Fetch attendance, courses, announcements, and clock concurrently.
      final responses = await Future.wait([
        _apiGet('/students/me/attendance', context),
        _apiGet('/students/me/courses', context),
        _apiGet('/students/me/announcements', context),
      ]);
      if (!current()) return;
      final attendanceRes = responses[0];
      final coursesRes = responses[1];
      final announcementsRes = responses[2];

      if (attendanceRes.statusCode != 200) {
        throw Exception(
          _detailOf(
            attendanceRes,
            tr('Could not load attendance ({code}).', {
              'code': attendanceRes.statusCode,
            }),
          ),
        );
      }
      if (coursesRes.statusCode != 200) {
        throw Exception(
          _detailOf(
            coursesRes,
            tr('Could not load timetable ({code}).', {
              'code': coursesRes.statusCode,
            }),
          ),
        );
      }
      if (announcementsRes.statusCode != 200) {
        throw Exception(
          _detailOf(
            announcementsRes,
            tr('Could not load announcements ({code}).', {
              'code': announcementsRes.statusCode,
            }),
          ),
        );
      }

      final List<dynamic> rows =
          jsonDecode(attendanceRes.body) as List<dynamic>;
      final history = rows.map((r) => attendanceHistoryRow(r as Map, ApiConfig.now)).toList();
      final checkedIn = history.any((r) => r['status'] == 'Verified' && attendanceOnDate(r, ApiConfig.now));

      final List<dynamic> rawCoursesList =
          jsonDecode(coursesRes.body) as List<dynamic>;
      final loadedSchedule = _mapStudentSchedule(rawCoursesList);

      final List<dynamic> rawAnnouncementsList =
          jsonDecode(announcementsRes.body) as List<dynamic>;
      final List<Map<String, dynamic>> loadedAnnouncements = [];
      for (final a in rawAnnouncementsList) {
        loadedAnnouncements.add({
          'id': a['id'],
          'title': a['title'],
          'content': a['content'],
          'faculty': a['faculty'],
          'department': a['department'],
          'created_at': a['created_at'],
          'priority': a['priority'],
          'publisher': a['publisher'],
          'image_base64': a['image_base64'],
          'publish_start': a['publish_start'],
          'publish_end': a['publish_end'],
          'target_scope': a['target_scope'],
          'target_role': a['target_role'],
          'target_programme_code': a['target_programme_code'],
          'target_course_code': a['target_course_code'],
          'target_group': a['target_group'],
          'attachment_name': a['attachment_name'],
          'external_link': a['external_link'],
        });
      }

      setState(() {
        attendanceHistory = history;
        isCheckedInToday = checkedIn;
        studentSchedule = loadedSchedule;
        studentAnnouncements = loadedAnnouncements;
        isDatabaseOffline = false;
      });

      // Persist to local cache
      final rawRecords = rows.cast<Map<String, dynamic>>();
      await LocalCacheService.saveAttendanceCache(rawRecords, owner: owner, server: server);
      if (!current()) return;
      await prefs.setString(
        LocalCacheService.cacheKey('cached_student_schedule', owner, server),
        jsonEncode(loadedSchedule),
      );
      await prefs.setString(
        LocalCacheService.cacheKey('cached_student_announcements', owner, server),
        jsonEncode(loadedAnnouncements),
      );
    } catch (e) {
      if (!current()) return;
      final msg = e.toString();
      debugPrint("Attendance sync failed: $e");

      if (!msg.contains("Not authenticated")) {
        setState(() => isDatabaseOffline = true);

        // If we don't have any cached data at all, show the offline snackbar alert
        if (!hasCachedData && mounted) {
          ScaffoldMessenger.of(context).showSnackBar(
            SnackBar(
              content: Text(
                tr('Working Offline: {v}', {'v': _friendlyError(e)}),
              ),
              backgroundColor: const Color(0xFFDC2626),
            ),
          );
        }
      }
    } finally {
      if (current()) setState(() => isSyncing = false);
    }
  }

  // Real check-in execution.
  //
  // SECURITY: attendance is recorded ONLY through the FastAPI backend so the
  // server can observe the true source IP and enforce campus-network policy.
  // The previous direct-to-Supabase write was removed because a decompiled APK
  // could otherwise bypass every verification layer using the embedded DB
  // credentials.
  Future<void> submitAttendance(
    dynamic sessionId,
    String courseCode,
    String courseName,
    String imageBase64,
    bool livenessPassed,
    BuildContext context, {
    int? challengeMs,
    Map<String, dynamic>? extraDetails,
  }) async {
    final owner = _studentUserId,
        token = studentAuthToken,
        server = ApiConfig.getEffectiveUrl();
    final generation = _studentGeneration;
    final attemptKey = '$server|$token|$sessionId';
    final challenge = extraDetails?['challenge_token']?.toString();
    if (_attendanceInFlight.contains(attemptKey) ||
        (challenge != null && _submittedAttendanceChallenges.contains(challenge))) {
      return;
    }
    _attendanceInFlight.add(attemptKey);
    if (challenge != null) _submittedAttendanceChallenges.add(challenge);
    final requestId = newCheckInId();
    final capturedAt = DateTime.now().toUtc();
    bool current() =>
        mounted && isStudentLoggedIn && owner == _studentUserId && token == studentAuthToken &&
        server == ApiConfig.getEffectiveUrl() && generation == _studentGeneration;
    setState(() => isSyncing = true);
    // Opens at once and becomes the result when the server answers, so the student is never left guessing.
    final progress = showCheckInProgressDialog(context, courseCode: courseCode, courseName: courseName);
    String detail(String key) => extraDetails?[key]?.toString() ?? '';
    try {
      // 1. Collect live network facts for location corroboration.
      final netInfo = await NetworkInfoService.collect();
      final netPayload = netInfo.toPayload();

      // 2. Submit to the backend (authoritative path — no direct DB write).
      final apiUrl = server;
      final http.Response response;
      final deviceId = await LocalCacheService.getOrCreateDeviceId();
      Map<String, dynamic> checkInPayload = {
        'wifi_ssid': netPayload['wifi_ssid'],
        'image_base64': imageBase64,
        'liveness_passed': livenessPassed,
        'bssid': netPayload['bssid'],
        'gateway_ip': netPayload['gateway_ip'],
        'local_ip': netPayload['local_ip'],
        'liveness_challenge_ms': challengeMs,
        'challenge_token': extraDetails?['challenge_token'],
        'device_id': deviceId,
      };
      if (!current()) return;
      try {
        response = await http
            .post(
              Uri.parse('$apiUrl/sessions/$sessionId/attend'),
              headers: {
                'Content-Type': 'application/json',
                'Authorization': 'Bearer $token',
              },
              body: jsonEncode(checkInPayload),
            )
            .timeout(const Duration(seconds: 45));
      } on TimeoutException {
        await LocalCacheService.enqueueCheckIn(
          owner,
          server,
          sessionId,
          requestId,
          capturedAt,
          checkInPayload,
          classLabel: '$courseCode — $courseName',
        );
        if (current()) {
          _offlineRows = await LocalCacheService.pendingCheckIns(owner, server);
          if (!current()) return;
          setState(() {});
          progress.savedOnPhone(timeSlot: detail('timeSlot'), room: detail('room'), classGroup: detail('classGroup'));
        }
        return;
      } on http.ClientException {
        await LocalCacheService.enqueueCheckIn(
          owner,
          server,
          sessionId,
          requestId,
          capturedAt,
          checkInPayload,
          classLabel: '$courseCode — $courseName',
        );
        if (current()) {
          _offlineRows = await LocalCacheService.pendingCheckIns(owner, server);
          if (!current()) return;
          setState(() {});
          progress.savedOnPhone(timeSlot: detail('timeSlot'), room: detail('room'), classGroup: detail('classGroup'));
        }
        return;
      }

      if (!current()) return;
      if (response.statusCode != 200) {
        String error = 'Verification failed';
        try {
          error = jsonDecode(response.body)['detail'] ?? error;
        } catch (_) {
          error = tr('Server error {code}.', {'code': response.statusCode});
        }
        if ((response.statusCode == 400 || response.statusCode == 409) &&
            isAlreadyCheckedInError(error)) {
          progress.alreadyCheckedIn();
          try { await syncData(context); } catch (_) {}
          return;
        }
        throw Exception(error);
      }

      final verification = checkInVerification(
        jsonDecode(response.body) as Map<String, dynamic>,
      );

      // The server has recorded it: confirm now. The refreshes below can take 25 s or more on a busy server,
      // and a failure in them must not turn a recorded check-in into a "check-in failed" dialog.
      progress.succeed(
        courseCode: courseCode,
        courseName: courseName,
        timeSlot: detail('timeSlot'),
        room: detail('room'),
        classGroup: detail('classGroup'),
        lecturerName: detail('lecturerName'),
        lecturerRole: detail('lecturerRole'),
        wifiVerified: verification.wifiVerified,
        livenessPassed: verification.livenessPassed,
      );
      try {
        for (final row in await LocalCacheService.pendingCheckIns(
          owner,
          server,
        )) {
          if (row['owner'] == owner &&
              row['session_id'].toString() == sessionId.toString()) {
            await LocalCacheService.updateCheckIn(
              row['id'] as int,
              owner,
              'synced',
              'Attendance recorded.',
            );
          }
        }
        if (!current()) return;
        try {
          await refreshStudentFaceStatus();
        } catch (_) {}
        await syncData(context);
      } catch (e) {
        debugPrint('Refresh after check-in failed: ${e.runtimeType}');
      }
    } catch (e) {
      if (current()) {
        // Red result with the reason; Try again reopens the scan when the dashboard passed a way to do so.
        final retry = extraDetails?['retry'];
        final raw = e.toString().replaceAll("Exception: ", "").trim();
        final friendly = _friendlyStudentError(raw);
        progress.fail(
          // The server's exact words (e.g. the IP it saw) under the plain reason, so the cause can be checked.
          friendly == raw ? raw : '$friendly\n\nServer: $raw',
          onRetry: retry is Future<void> Function() ? () => retry() : null,
        );
      }
    } finally {
      progress.dismissIfWaiting();   // signed out or switched account before the answer: nothing to report here
      _attendanceInFlight.remove(attemptKey);
      if (current()) setState(() => isSyncing = false);
    }
  }

  // Register facial signature via the backend (no direct DB).
  //
  // The parameter is `_` on purpose: `context` below must resolve to the State's
  // own (alive while mounted), and both the parameter and the MaterialPageRoute
  // builder used to shadow it. FaceScannerScreen fires
  // onScanComplete without awaiting it and pops itself immediately, so a builder
  // context would already be deactivated by the time the ~2.5s POST returns:
  // showDialog on it throws "deactivated widget's ancestor", and because that
  // throw happens inside the catch block it surfaced nowhere. A backend 400 then
  // looked to the student like the scan simply did nothing.
  Future<void> registerFace(BuildContext _) async {
    if (_registeringFace || _savingFace || isSyncing || _faceRegistrationPending) return;
    setState(() => _registeringFace = true);
    final ownerToken = studentAuthToken;
    final ownerServer = ApiConfig.getEffectiveUrl();
    final ownerGeneration = _studentGeneration;
    bool current() =>
        mounted &&
        _studentGeneration == ownerGeneration &&
        studentAuthToken == ownerToken &&
        isStudentLoggedIn &&
        ApiConfig.getEffectiveUrl() == ownerServer;
    try {
      await refreshStudentFaceStatus();
      if (!current()) return;
      if (isFaceRegistered) {
        showErrorDialog(
          'Your face is already registered and cannot be changed in the app. Visit the administration office if you need a reset.',
          context,
        );
        return;
      }
    } catch (error) {
      if (current()) showErrorDialog(_friendlyError(error), context);
      return;
    } finally {
      if (current()) setState(() => _registeringFace = false);
    }
    if (!current() || isFaceRegistered) return;
    final registrationVersion = _faceRegistrationVersion;
    var scanSubmitted = false;
    setState(() => _registeringFace = true);
    try {
      await Navigator.push(
        context,
        MaterialPageRoute(
          builder: (_) => FaceScannerScreen(
            title: tr('Face Registration'),
            onScanComplete:
                (
                  imageBase64,
                  livenessPassed, {
                  int? challengeMs,
                  String? challengeToken,
                }) async {
                  if (!current() || scanSubmitted) return;
                  scanSubmitted = true;
                  if (imageBase64 == null || imageBase64.isEmpty) {
                    ScaffoldMessenger.of(context).showSnackBar(
                      SnackBar(
                        content: Text(
                          tr(
                            'Face registration cancelled: no selfie captured.',
                          ),
                        ),
                        backgroundColor: Color(0xFFDC2626),
                      ),
                    );
                    return;
                  }
                  if (!livenessPassed) {
                    ScaffoldMessenger.of(context).showSnackBar(
                      SnackBar(
                        content: Text(
                          tr(
                            'Liveness check not completed. Please try the gesture challenge again.',
                          ),
                        ),
                        backgroundColor: Color(0xFFDC2626),
                      ),
                    );
                    return;
                  }

                  setState(() {
                    _savingFace = true;
                    _faceRegistrationPending = true;
                    isSyncing = true;
                  });
                  try {
                    // Registration is confirmed only after the server verifies the live face.
                    final apiUrl = ownerServer;
                    final http.Response response;
                    try {
                      response = await http
                          .post(
                            Uri.parse('$apiUrl/students/me/face'),
                            headers: {
                              'Content-Type': 'application/json',
                              'Authorization': 'Bearer $ownerToken',
                            },
                            body: jsonEncode({
                              'image_base64': imageBase64,
                              'registration_version': registrationVersion,
                            }),
                          )
                          .timeout(const Duration(seconds: 45));
                    } on TimeoutException {
                      await _confirmPendingFaceRegistration(current);
                      return;
                    } catch (_) {
                      await _confirmPendingFaceRegistration(current);
                      return;
                    }

                    if (!current()) return;
                    if (isFaceRegistered && !_faceRegistrationPending) return;
                    if (response.statusCode != 200) {
                      if (response.statusCode == 409) {
                        // Already registered is success; a rejected stale revision is a failure.
                        await refreshStudentFaceStatus();
                        if (!current() || isFaceRegistered) return;
                      }
                      // A gateway/server error does not prove that the write failed.
                      if (response.statusCode >= 500 ||
                          response.statusCode == 408) {
                        await _confirmPendingFaceRegistration(current);
                        return;
                      }
                      setState(() => _faceRegistrationPending = false);
                      throw Exception(
                        _detailOf(
                          response,
                          tr('Face registration failed ({code}).', {
                            'code': response.statusCode,
                          }),
                        ),
                      );
                    }

                    if (!current()) return;
                    Map<String, dynamic> result;
                    try {
                      result = jsonDecode(response.body) as Map<String, dynamic>;
                    } catch (_) {
                      await _confirmPendingFaceRegistration(current);
                      return;
                    }
                    if (result['is_face_registered'] != true) {
                      await _confirmPendingFaceRegistration(current);
                      return;
                    }
                    setState(() {
                      _faceStatusGeneration++;
                      isFaceRegistered = true;
                      _faceRegistrationVersion =
                          result['registration_version'] as String?;
                    });
                    _faceRegistrationSucceeded();
                  } catch (e) {
                    if (current()) {
                      if (_faceRegistrationPending) {
                        await _confirmPendingFaceRegistration(current);
                      } else {
                        showErrorDialog(_friendlyError(e), context);
                      }
                    }
                  } finally {
                    if (current()) {
                      setState(() {
                        _savingFace = false;
                        isSyncing = false;
                      });
                    }
                  }
                },
          ),
        ),
      );
    } finally {
      if (current()) setState(() => _registeringFace = false);
    }
  }

  void _faceRegistrationSucceeded() {
    if (!_faceRegistrationPending) return;
    setState(() => _faceRegistrationPending = false);
    ScaffoldMessenger.of(context).removeCurrentSnackBar();
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(
      content: Text(tr('Registration Successful. Your face is registered.')),
      backgroundColor: const Color(0xFF10B981),
    ));
  }

  Future<void> _confirmPendingFaceRegistration(bool Function() current) async {
    if (!current() || _confirmingFaceRegistration) return;
    setState(() => _confirmingFaceRegistration = true);
    try {
      // Five GETs of at most 8 seconds plus four 5-second gaps: at most 60 seconds.
      for (var attempt = 0; attempt < 5 && current() && _faceRegistrationPending; attempt++) {
        try {
          await refreshStudentFaceStatus(
            timeout: const Duration(seconds: 8),
          );
        } catch (_) {
          // A failed status GET cannot establish whether the POST committed.
        }
        if (!current() || !_faceRegistrationPending) return;
        if (attempt < 4) await Future<void>.delayed(const Duration(seconds: 5));
      }
      if (current() && _faceRegistrationPending) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(
          content: Text(tr('Registration Pending / Status Unknown. Refresh registration status later; do not submit another selfie.')),
        ));
      }
    } finally {
      if (current()) setState(() => _confirmingFaceRegistration = false);
    }
  }

  Future<void> refreshStudentFaceStatus({Duration timeout = const Duration(seconds: 12)}) async {
    final token = studentAuthToken;
    final server = ApiConfig.getEffectiveUrl();
    final ownerGeneration = _studentGeneration;
    if (token.isEmpty) return;
    final generation = ++_faceStatusGeneration;
    // Do not reuse the path-only GET cache across account/server switches.
    final http.Response response;
    try {
      response = await http
          .get(
            Uri.parse('$server/students/me/face/status'),
            headers: {'Authorization': 'Bearer $token'},
          )
          .timeout(timeout);
    } catch (_) {
      if (!mounted || generation != _faceStatusGeneration ||
          ownerGeneration != _studentGeneration || token != studentAuthToken ||
          server != ApiConfig.getEffectiveUrl()) {
        return;
      }
      rethrow;
    }
    if (!mounted ||
        generation != _faceStatusGeneration ||
        ownerGeneration != _studentGeneration ||
        token != studentAuthToken ||
        server != ApiConfig.getEffectiveUrl()) {
      return;
    }
    if (response.statusCode != 200) {
      throw StateError(
        _detailOf(response, 'Unable to load face registration status.'),
      );
    }
    final result = jsonDecode(response.body) as Map<String, dynamic>;
    if (result['is_face_registered'] is! bool ||
        !result.containsKey('registration_version')) {
      throw StateError(
        'Face registration status could not be confirmed. Please refresh and try again.',
      );
    }
    setState(() {
      isFaceRegistered = result['is_face_registered'] == true;
      _faceRegistrationVersion = result['registration_version'] as String?;
    });
    if (isFaceRegistered && _faceRegistrationPending) {
      _faceRegistrationSucceeded();
    }
  }

  /// True when the server confirmed the sign-out (or the session had already ended there).
  Future<bool> _endServerSession(String token, {bool notify = true}) async {
    if (token.isEmpty) return true;
    // Request revocation immediately, independently of device unregistration.
    unawaited(MobilePush.unbind(token));
    try {
      await AccountSecurity.request(
        ApiConfig.getEffectiveUrl(),
        token,
        '/auth/logout',
        body: {},
      ).timeout(const Duration(seconds: 9));
      return true;
    } catch (failure) {
      if (failure is SecurityFailure && [401, 403].contains(failure.status)) {
        return true;
      }
      if (notify && mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(
            content: Text(
              tr('Signed out locally; server sign-out could not be confirmed.'),
            ),
          ),
        );
      }
      return false;
    }
  }

  /// Logout pressed by the user: "Signing out…" until the server answers, then "Signed out" (or, if it could not
  /// confirm, "Signed out on this device" with Continue). The account is cleared under the cover either way.
  Future<void> _signOutWithCover(bool student) async {
    if (_authCover != null) return;
    final attempt = ++_signOutAttempt;
    final token = student ? studentAuthToken : staffAuthToken;
    setState(() {
      _coverSigningIn = false;
      _signingOutStudent = student;
      _authCover = AuthCover.pending;
    });
    final confirmed = await _endServerSession(token, notify: false);
    if (!mounted || attempt != _signOutAttempt) return;
    student ? _clearStudentSession() : _clearStaffSession();
    setState(() => _authCover = confirmed ? AuthCover.done : AuthCover.local);
  }

  /// Back to sign in, after signing out waited 10 s: this device signs out now; the server request may still finish.
  void _cancelSignOut() {
    _signOutAttempt++;
    _signingOutStudent ? _clearStudentSession() : _clearStaffSession();
    setState(() => _authCover = null);
  }

  void handleStudentLogout() {
    unawaited(_endServerSession(studentAuthToken));
    _clearStudentSession();
  }

  void _clearStudentSession() {
    final owner = _studentUserId, server = ApiConfig.getEffectiveUrl();
    setState(() {
      _studentGeneration++;
      _pendingApiGets.clear();
      studentId = 0;
      studentName = "";
      studentCode = "";
      studentEmail = "";
      studentSchedule = [];
      isDatabaseOffline = false;
      if (_signingInPortal == null) isSyncing = false;
      studentAuthToken = "";
      _studentUserId = "";
      _offlineRows = [];
      isStudentLoggedIn = false;
      isFaceRegistered = false;
      _faceRegistrationVersion = null;
      _faceStatusGeneration++;
      _registeringFace = false;
      _savingFace = false;
      _faceRegistrationPending = false;
      _confirmingFaceRegistration = false;
      _attendanceInFlight.clear();
      _submittedAttendanceChallenges.clear();
      isCheckedInToday = false;
      attendanceHistory = [];
      studentAnnouncements = [];
    });
    SharedPreferences.getInstance()
        .then((prefs) {
          prefs.remove(LocalCacheService.cacheKey('cached_student_schedule', owner, server));
          prefs.remove(LocalCacheService.cacheKey('cached_student_announcements', owner, server));
          prefs.remove('cached_student_schedule');
          prefs.remove('cached_student_announcements');
          prefs.remove('cached_active_sessions');
        })
        .catchError((e) {
          debugPrint("Failed to clear logout cache: $e");
        });
  }

  void handleStaffLogout() {
    unawaited(_endServerSession(staffAuthToken));
    _clearStaffSession();
  }

  void _clearStaffSession() {
    final previousStaffId = staffId;
    final previousOwner = staffEmail.isNotEmpty ? staffEmail.trim().toLowerCase() : staffCode;
    final server = ApiConfig.getEffectiveUrl();
    setState(() {
      staffAuthToken = "";
      staffId = 0;
      staffName = "";
      staffCode = "";
      staffEmail = "";
      staffRole = "Staff";
      isStaffLoggedIn = false;
    });
    SharedPreferences.getInstance()
        .then((prefs) async {
          await prefs.remove(LocalCacheService.cacheKey('cached_staff_timetable', previousOwner, server));
          await prefs.remove(LocalCacheService.cacheKey('cached_staff_courses', previousOwner, server));
          await prefs.remove('cached_staff_${previousStaffId}_timetable');
          await prefs.remove('cached_staff_${previousStaffId}_courses');
        })
        .catchError((e) {
          debugPrint("Failed to clear staff logout cache: $e");
        });
  }

  String _friendlyStudentError(String rawMsg) => friendlyStudentError(rawMsg);

  void showErrorDialog(String message, BuildContext context) {
    final friendlyMsg = _friendlyStudentError(message);
    showDialog(
      context: context,
      builder: (ctx) {
        final isDark = Theme.of(ctx).brightness == Brightness.dark;
        return AlertDialog(
          shape: RoundedRectangleBorder(
            borderRadius: BorderRadius.circular(20),
          ),
          backgroundColor: isDark ? const Color(0xFF222222) : Colors.white,
          title: Row(
            children: [
              Icon(
                Icons.error_outline_rounded,
                color: Color(0xFFEF4444),
                size: 26,
              ),
              SizedBox(width: 10),
              Text(
                tr(friendlyMsg.startsWith('Face Already Registered:') ? 'Face Already Registered' : 'Verification Failed'),
                style: TextStyle(fontWeight: FontWeight.bold, fontSize: 18),
              ),
            ],
          ),
          content: Text(
            tr(friendlyMsg),
            style: TextStyle(
              fontSize: 13,
              height: 1.4,
              color: isDark ? const Color(0xFFCBD5E1) : const Color(0xFF334155),
            ),
          ),
          actions: [
            ElevatedButton(
              style: ElevatedButton.styleFrom(
                backgroundColor: const Color(0xFFEF4444),
                foregroundColor: Colors.white,
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(12),
                ),
              ),
              onPressed: () => Navigator.pop(ctx),
              child: Text(
                tr('Got It'),
                style: TextStyle(fontWeight: FontWeight.bold),
              ),
            ),
          ],
        );
      },
    );
  }

  @override
  Widget build(BuildContext context) {
    Widget bodyContent;
    final timetableToken = studentAuthToken;
    switch (selectedTab) {
      case 0: // Home Landing
        bodyContent = HomeScreen(
          announcements: publicAnnouncements,
          onRefresh: fetchPublicAnnouncements,
          onSettingsPressed: _openSettings,
          onTabSelected: _selectPortal,
        );
        break;
      case 1: // Student Portal
        bodyContent = isStudentLoggedIn
            ? !isFaceRegistered
                  ? FaceRegistrationRequired(
                      studentName: studentName,
                      busy: _registeringFace || _savingFace || isSyncing,
                      pending: _faceRegistrationPending,
                      onRegister: () => registerFace(context),
                      onLogout: () => _signOutWithCover(true),
                      onRefresh: () async {
                        try {
                          await refreshStudentFaceStatus();
                        } catch (error) {
                          if (mounted) {
                            showErrorDialog(_friendlyError(error), context);
                          }
                        }
                      },
                    )
                  : MainScreen(
                      key: ValueKey(jsonEncode([ApiConfig.getEffectiveUrl(), _studentUserId, studentAuthToken])),
                      studentId: studentId,
                      studentName: studentName,
                      studentCode: studentCode,
                      studentEmail: studentEmail,
                      authToken: studentAuthToken,
                      isFaceRegistered: isFaceRegistered,
                      isCheckedInToday: isCheckedInToday,
                      attendanceHistory: attendanceHistory,
                      studentSchedule: studentSchedule,
                      announcements: studentAnnouncements,
                      isDatabaseOffline: isDatabaseOffline,
                      isSyncing: isSyncing,
                      onLogout: () => _signOutWithCover(true),
                      onSyncRequested: () => syncData(context),
                      onTimetableRefresh: refreshStudentTimetable,
                      onTimetableWeek: (day) => refreshStudentTimetable(onDate: day),
                      onTimetableWeekChanges: (monday) => fetchStudentTimetableChanges(monday, timetableToken),
                      onAttendanceRefresh: refreshStudentAttendance,
                      onAnnouncementsRefresh: refreshStudentAnnouncements,
                      onCheckInComplete:
                          (
                            sessId,
                            courseCode,
                            courseName,
                            imageBase64,
                            livenessPassed, {
                            int? challengeMs,
                            Map<String, dynamic>? extraDetails,
                          }) => submitAttendance(
                            sessId,
                            courseCode,
                            courseName,
                            imageBase64,
                            livenessPassed,
                            context,
                            challengeMs: challengeMs,
                            extraDetails: extraDetails,
                          ),
                      onRegisterFace: () => registerFace(context),
                      onFaceStatusRefresh: refreshStudentFaceStatus,
                    )
            : LoginScreen(
                portalType: 'student',
                isSyncing: _portalBusy('student'),
                error: _loginErrors['student'],
                onDismissError: () => setState(() => _loginErrors.remove('student')),
                onLogin: (emailOrId, pass, portal) =>
                    handleLogin(emailOrId, pass, portal, context),
                onBackPressed: () => setState(() => selectedTab = 0),
              );
        break;
      case 2: // Staff Portal
        bodyContent = isStaffLoggedIn
            ? StaffDashboard(
                key: ValueKey(jsonEncode([ApiConfig.getEffectiveUrl(), staffEmail, staffAuthToken])),
                staffId: staffId,
                staffName: staffName,
                staffCode: staffCode,
                staffEmail: staffEmail,
                staffRole: staffRole,
                authToken: staffAuthToken,
                apiBaseUrl: ApiConfig.getEffectiveUrl(),
                isDatabaseOffline: isDatabaseOffline,
                isSyncing: isSyncing,
                onLogout: () => _signOutWithCover(false),
                onSyncRequested: () =>
                    syncData(context), // Reuses direct check syncs
              )
            : LoginScreen(
                portalType: 'staff',
                isSyncing: _portalBusy('staff'),
                error: _loginErrors['staff'],
                onDismissError: () => setState(() => _loginErrors.remove('staff')),
                onLogin: (emailOrId, pass, portal) =>
                    handleLogin(emailOrId, pass, portal, context),
                onBackPressed: () => setState(() => selectedTab = 0),
              );
        break;
      default:
        bodyContent = HomeScreen(
          announcements: publicAnnouncements,
          onRefresh: fetchPublicAnnouncements,
          onSettingsPressed: _openSettings,
          onTabSelected: _selectPortal,
        );
    }

    final isDarkMode = Theme.of(context).brightness == Brightness.dark;

    return Scaffold(
      body: Stack(
        children: [
          const AuroraBackground(),

          // The saved-attendance bar sits in the body under the screen, so the scene, not a plain band, is behind it.
          Column(
            mainAxisAlignment: MainAxisAlignment.spaceBetween,
            children: [
              Flexible(
                child: AnimatedSwitcher(
                  key: ValueKey(jsonEncode([_studentGeneration, staffAuthToken])),
                  duration: const Duration(milliseconds: 300),
                  child: KeyedSubtree(
                    key: ValueKey(
                      'tab_${selectedTab}_logged_${isStudentLoggedIn || isStaffLoggedIn}',
                    ),
                    child: bodyContent,
                  ),
                ),
              ),
              // Only while an attempt still needs the phone or the student; once all are recorded the bar goes away.
              if (isStudentLoggedIn && selectedTab == 1 && _offlineRows.any(offlineWaiting)) _savedAttendanceBar(),
            ],
          ),

          // Loading Overlay (Shimmer Skeleton Screen)
          if (_authCover == null &&
              _signingInPortal == null &&
              _initializingApp &&
              !isStudentLoggedIn &&
              !isStaffLoggedIn)
            Positioned.fill(
              child: Container(
                color: isDarkMode
                    ? const Color(0xFF181818)
                    : const Color(0xFFF8FAFC),
                child: SafeArea(
                  child: ShimmerLoading(
                    isLoading: true,
                    // Each portal previews its own dashboard while signing in.
                    child:
                        selectedTab == 2
                        ? const ShimmerStaffSkeleton()
                        : const ShimmerSkeleton(),
                  ),
                ),
              ),
            ),

          if (_authCover != null)
            Positioned.fill(
              child: AuthTransitionOverlay(
                signingIn: _coverSigningIn,
                state: _authCover!,
                onDone: () => setState(() => _authCover = null),
                onCancel: _coverSigningIn ? _cancelSignIn : _cancelSignOut,
              ),
            ),
        ],
      ),
      bottomNavigationBar: _buildBottomNavigationBar(),
    );
  }

  Widget _savedAttendanceBar() {
    return SafeArea(
      top: false,
      child: Builder(builder: (context) {
        final dark = Theme.of(context).brightness == Brightness.dark;
        final waiting = _offlineRows.where(offlineWaiting).toList();
        // The most urgent state colours the bar: something to fix, then still waiting, then with the lecturer.
        final statuses = {for (final row in waiting) '${row['status'] ?? 'pending'}'};
        final look = offlineStatusLook(['failed', 'rejected', 'cancelled', 'pending', 'needs_review']
            .firstWhere(statuses.contains, orElse: () => statuses.first));
        return Padding(
          // Same side margin as the dashboard cards above it.
          padding: const EdgeInsets.fromLTRB(16, 0, 16, 8),
          child: Material(
            // Solid, so the scene behind never shows through the text.
            color: Color.alphaBlend(look.color.withValues(alpha: dark ? .18 : .08), dark ? const Color(0xFF222222) : Colors.white),
            elevation: 6,
            shadowColor: Colors.black.withValues(alpha: dark ? .5 : .18),
            surfaceTintColor: Colors.transparent,
            shape: RoundedRectangleBorder(
              borderRadius: BorderRadius.circular(16),
              side: BorderSide(color: look.color.withValues(alpha: .35)),
            ),
            clipBehavior: Clip.antiAlias,
            child: InkWell(
              // A full page with its own Back header, so the dashboard's header and tabs are not left showing behind it.
              onTap: () => Navigator.of(context).push(MaterialPageRoute<void>(
                builder: (ctx) => OfflineQueueSheet(
                  rows: _offlineRows,
                  onRefresh: () async {
                    await _syncOffline();
                    return _offlineRows;
                  },
                ),
              )),
              child: Padding(
                padding: const EdgeInsets.fromLTRB(12, 10, 8, 10),
                child: Row(children: [
                  Container(
                    width: 36,
                    height: 36,
                    decoration: BoxDecoration(color: look.color.withValues(alpha: .16), shape: BoxShape.circle),
                    child: _offlineBusy
                        ? Padding(
                            padding: const EdgeInsets.all(9),
                            child: CircularProgressIndicator(strokeWidth: 2.2, color: look.color),
                          )
                        : Icon(look.icon, size: 19, color: look.color),
                  ),
                  const SizedBox(width: 12),
                  Expanded(
                    child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                      Text(
                        tr('Saved attendance attempts ({_offlineRowsCount})', {
                          '_offlineRowsCount': waiting.length,
                        }),
                        style: TextStyle(fontSize: 13.5, fontWeight: FontWeight.w800, color: dark ? Colors.white : const Color(0xFF0F172A)),
                      ),
                      const SizedBox(height: 2),
                      Text(
                        tr(waiting.map(_offlineLabel).toSet().join(' · ')),
                        maxLines: 2,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(fontSize: 11.5, fontWeight: FontWeight.w600, color: look.color),
                      ),
                    ]),
                  ),
                  Icon(Icons.chevron_right_rounded, color: look.color),
                ]),
              ),
            ),
          ),
        );
      }),
    );
  }

  Widget _buildBottomNavigationBar() {
    final isDarkMode = Theme.of(context).brightness == Brightness.dark;
    final surfaceColor = isDarkMode ? const Color(0xFF222222) : Colors.white;
    return Container(
      decoration: BoxDecoration(
        color: surfaceColor,
        border: Border(
          top: BorderSide(
            color: isDarkMode
                ? const Color(0xFF333333)
                : const Color(0xFFE2E8F0),
            width: 1,
          ),
        ),
        boxShadow: [
          BoxShadow(
            color: isDarkMode
                ? Colors.black.withValues(alpha: 0.3)
                : const Color(0xFF64748B).withValues(alpha: 0.1),
            blurRadius: 14,
            offset: const Offset(0, -4),
          ),
        ],
      ),
      child: SafeArea(
        top: false,
        minimum: const EdgeInsets.only(top: 4),
        child: SizedBox(
          width: double.infinity,
          child: BottomNavigationBar(
            currentIndex: selectedTab,
            onTap: _selectPortal,
            backgroundColor: surfaceColor,
            elevation: 0,
            type: BottomNavigationBarType.fixed,
            selectedFontSize: 12,
            unselectedFontSize: 12,
            selectedItemColor: const Color(0xFF2563EB),
            unselectedItemColor: isDarkMode
                ? const Color(0xFFCBD5E1)
                : const Color(0xFF475569),
            selectedLabelStyle: GoogleFonts.inter(fontWeight: FontWeight.bold),
            unselectedLabelStyle: GoogleFonts.inter(
              fontWeight: FontWeight.w500,
            ),
            items: [
              BottomNavigationBarItem(
                icon: Icon(Icons.home_outlined, size: 18),
                activeIcon: Icon(
                  Icons.home,
                  size: 18,
                  color: Color(0xFF2563EB),
                ),
                label: tr('Home'),
              ),
              BottomNavigationBarItem(
                icon: Icon(Icons.person_outline, size: 18),
                activeIcon: Icon(
                  Icons.person,
                  size: 18,
                  color: Color(0xFF2563EB),
                ),
                label: tr('Student'),
              ),
              BottomNavigationBarItem(
                icon: Icon(Icons.people_outline, size: 18),
                activeIcon: Icon(
                  Icons.people,
                  size: 18,
                  color: Color(0xFF2563EB),
                ),
                label: tr('Staff'),
              ),
            ],
          ),
        ),
      ),
    );
  }
}
