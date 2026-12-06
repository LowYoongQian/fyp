import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:fyp_flutter/main.dart' as app;
import 'package:fyp_flutter/screens/student/full_timetable_screen.dart';
import 'package:fyp_flutter/screens/student/student_dashboard_screen.dart';
import 'package:integration_test/integration_test.dart';
import 'package:shared_preferences/shared_preferences.dart';

const server = 'http://10.0.2.2:58015';
const firstStudent = String.fromEnvironment('QA_TIMETABLE_STUDENT_A');
const secondStudent = String.fromEnvironment('QA_TIMETABLE_STUDENT_B');
const overnightEnd = String.fromEnvironment('QA_TIMETABLE_OVERNIGHT_END');

Future<void> until(WidgetTester tester, bool Function() ready) async {
  final timer = Stopwatch()..start();
  while (!ready() && timer.elapsed < const Duration(seconds: 35)) {
    await tester.pump(const Duration(milliseconds: 100));
  }
  expect(
    ready(),
    isTrue,
    reason: 'Expected timetable screen state within 35 seconds',
  );
}

void main() {
  final binding = IntegrationTestWidgetsFlutterBinding.ensureInitialized();
  app.ApiConfig.pinIntegrationTestServer(server);

  testWidgets(
    'student timetable renders dated changes and keeps cached accounts isolated',
    (tester) async {
      expect(firstStudent, endsWith('@student.school.edu'));
      expect(secondStudent, endsWith('@student.school.edu'));
      expect(overnightEnd, matches(r'^\d{4}-\d{2}-\d{2}$'));
      SharedPreferences.setMockInitialValues({'custom_api_url': server});
      app.ApiConfig.customUrl = server;
      await tester.pumpWidget(const app.MainApp());
      final dynamic root = tester.state(find.byType(app.AppRoot));
      await until(tester, () => !root.isSyncing);

      Future<void> loginAndOpen(String email) async {
        if (root.selectedTab != 1) {
          final portal = find.descendant(
            of: find.byType(BottomNavigationBar),
            matching: find.text('Student'),
          ).hitTestable();
          await until(tester, () => portal.evaluate().isNotEmpty);
          await tester.tap(portal);
          await until(tester, () => root.selectedTab == 1);
        }
        var settled = false;
        final Future<void> login = root.handleLogin(
          email,
          'Synthetic!123',
          'student',
          root.context,
        );
        login.whenComplete(() => settled = true);
        final notNow = find.text('Not now').hitTestable();
        await until(tester, () => settled || notNow.evaluate().isNotEmpty);
        if (!settled) {
          await tester.tap(notNow);
          final skip = find.text('Skip for now').hitTestable();
          await until(tester, () => settled || skip.evaluate().isNotEmpty);
          if (!settled) await tester.tap(skip);
        }
        await until(tester, () => settled);
        await login;
        expect(root.isFaceRegistered, isTrue);
        await until(
          tester,
          () => find.byType(MainScreen).evaluate().isNotEmpty,
        );
        final timetable = find.byKey(const ValueKey('student-full-timetable'));
        await until(tester, () => timetable.evaluate().isNotEmpty);
        await tester.ensureVisible(timetable);
        await until(tester, () => timetable.hitTestable().evaluate().isNotEmpty);
        await tester.tap(timetable.hitTestable());
        await until(
          tester,
          () => find.byType(FullTimetableScreen).evaluate().isNotEmpty,
        );
      }

      var surfaceConverted = false;
      Future<void> screenshot(String name) async {
        if (!surfaceConverted) {
          await binding.convertFlutterSurfaceToImage();
          surfaceConverted = true;
        }
        await tester.pump(const Duration(milliseconds: 350));
        await binding.takeScreenshot(name);
      }

      await loginAndOpen(firstStudent);
      await until(tester, () => find.text('Cancelled').evaluate().length == 2);
      expect(find.text('R-ST-T1'), findsOneWidget);
      expect(
        root.studentSchedule.toString(),
        isNot(contains('QA Overnight Room')),
      );
      await screenshot('student-flutter-cancelled');

      await tester.tap(find.byKey(const ValueKey('timetable-day-6')));
      await until(
        tester,
        () => find.text('QA Overnight Room').evaluate().isNotEmpty,
      );
      expect(find.text('Replacement class'), findsOneWidget);
      expect(find.text('MA Bee'), findsOneWidget);
      expect(find.text('12:30 AM ($overnightEnd)'), findsOneWidget);
      await screenshot('student-flutter-overnight');
      await tester.tap(find.byTooltip('Next week'));
      await tester.pump();
      expect(find.text('QA Overnight Room'), findsNothing);
      await tester.tap(find.byKey(const ValueKey('timetable-day-0')));
      await until(tester, () => find.text('R-ST-T1').evaluate().isNotEmpty);
      expect(find.text('Cancelled'), findsNothing);

      Navigator.of(tester.element(find.byType(FullTimetableScreen))).pop();
      await until(
        tester,
        () => find.byType(FullTimetableScreen).evaluate().isEmpty,
      );
      root.handleStudentLogout();
      await until(tester, () => !root.isStudentLoggedIn && !root.isSyncing);
      await loginAndOpen(secondStudent);
      await until(tester, () => find.text('R-ST-T2').evaluate().isNotEmpty);
      expect(find.text('R-ST-T1'), findsNothing);
      expect(find.text('Cancelled'), findsNothing);
      await tester.tap(find.byKey(const ValueKey('timetable-day-6')));
      await tester.pump(const Duration(milliseconds: 350));
      expect(find.text('QA Overnight Room'), findsNothing);
      expect(find.text('Replacement class'), findsNothing);

      await tester.pumpWidget(const SizedBox.shrink());
      await tester.pump();
    },
  );
}
