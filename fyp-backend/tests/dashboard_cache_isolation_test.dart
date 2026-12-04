// Real dashboard widgets with Mock HTTP/preferences; no camera or native SQLite.
import 'dart:async';
import 'dart:convert';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:google_fonts/google_fonts.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';
import '../../fyp_flutter/lib/main.dart';
import '../../fyp_flutter/lib/screens/student/face_scanner_screen.dart';
import '../../fyp_flutter/lib/screens/student/student_dashboard_screen.dart';
import '../../fyp_flutter/lib/screens/staff/staff_dashboard_screen.dart';

const secretA='PRIVATE-A-COURSE';
class CheckInRouteObserver extends NavigatorObserver {
  MaterialPageRoute<dynamic>? latestPage;

  @override
  void didPush(Route<dynamic> route, Route<dynamic>? previousRoute) {
    if (route is MaterialPageRoute<dynamic>) latestPage = route;
  }
}

Widget student(String owner)=>MaterialApp(home:Scaffold(body:MainScreen(
  key:ValueKey(owner),studentId:owner,studentName:'Synthetic $owner',studentCode:owner,
  studentEmail:'$owner@student.school.edu',authToken:owner,isFaceRegistered:true,
  isCheckedInToday:false,attendanceHistory:const [],studentSchedule:const [],announcements:const [],
  isDatabaseOffline:false,isSyncing:false,onLogout:(){},onSyncRequested:() async {},
  onTimetableRefresh:() async=>[],onRegisterFace:(){},
  onCheckInComplete:(a,b,c,d,e,{int? challengeMs,Map<String,dynamic>? extraDetails}){},
)));
Widget staff(String owner)=>MaterialApp(home:Scaffold(body:StaffDashboard(
  key:ValueKey(owner),staffId:0,staffName:'Synthetic $owner',staffCode:'T-$owner',
  staffEmail:'$owner@staff.school.edu',authToken:owner,apiBaseUrl:'http://127.0.0.1:1',
  isDatabaseOffline:false,isSyncing:false,onLogout:(){},onSyncRequested:(){},
)));
Future<void> frames(WidgetTester tester) async {for(var i=0;i<15;i++) {await tester.pump(const Duration(milliseconds:20));}}
void cleanup(WidgetTester tester) {
  addTearDown(() async {
    await tester.pumpWidget(const SizedBox.shrink());
    await tester.pump(const Duration(seconds:11)); // Drain disposed WebSocket connect timeouts.
  });
}
void main() {
  setUp(() {GoogleFonts.config.allowRuntimeFetching=false;ApiConfig.customUrl='http://127.0.0.1:1';SharedPreferences.setMockInitialValues({});});
  testWidgets('replacement room is displayed and its exact ID reaches the face scan and submission', (tester) async {
    cleanup(tester);
    final now = ApiConfig.now;
    final observer = CheckInRouteObserver();
    final submissions = <Map<String, dynamic>>[];
    String utc(Duration offset) => now.subtract(ApiConfig.campusTimezoneOffset).add(offset).toIso8601String();
    await http.runWithClient(() async {
      await tester.pumpWidget(MaterialApp(
        navigatorObservers: [observer],
        home: Scaffold(body: MainScreen(
          studentId: 'A', studentName: 'Synthetic A', studentCode: 'A',
          studentEmail: 'a@student.school.edu', authToken: 'A', isFaceRegistered: true,
          isCheckedInToday: false, attendanceHistory: const [], studentSchedule: const [], announcements: const [],
          isDatabaseOffline: false, isSyncing: false, onLogout: () {}, onSyncRequested: () async {},
          onTimetableRefresh: () async => [], onRegisterFace: () {},
          onCheckInComplete: (id, code, name, photo, live, {challengeMs, extraDetails}) {
            submissions.add({'id': id, ...?extraDetails});
          },
        )),
      ));
      await frames(tester);
      expect(find.textContaining('Room Replacement Room'), findsOneWidget);
      expect(find.textContaining('Room Weekly Room'), findsOneWidget);
      final button = tester.widget<ElevatedButton>(find.widgetWithText(ElevatedButton, 'Perform Face & WiFi Check-In'));
      button.onPressed!();
      final context = tester.element(find.byType(MainScreen));
      final scanner = observer.latestPage!.builder(context) as FaceScannerScreen;
      expect(scanner.sessionId, 'replacement-id');
      scanner.onScanComplete('synthetic-image', true, challengeToken: 'synthetic-token');
      expect(submissions.single['id'], 'replacement-id');
      expect(submissions.single['room'], 'Replacement Room');
      expect(submissions.single['challenge_token'], 'synthetic-token');
      await tester.pumpWidget(const SizedBox.shrink());
      await tester.pump(const Duration(seconds: 11));
    }, () => MockClient((request) async {
      if (request.url.path != '/students/me/active-sessions') return http.Response('[]', 200);
      return http.Response(jsonEncode([
        {'id': 'weekly-id', 'course_code': 'ST', 'class_group': 'G1', 'meeting_id': 'weekly-meeting',
          'checkin_state': 'waiting', 'room': 'Weekly Room',
          'scheduled_start': utc(const Duration(minutes: 20)), 'scheduled_end': utc(const Duration(hours: 2))},
        {'id': 'replacement-id', 'course_code': 'ST', 'class_group': 'G1', 'is_replacement': true,
          'checkin_state': 'eligible', 'room': 'Replacement Room',
          'scheduled_start': utc(const Duration(minutes: -20)), 'scheduled_end': utc(const Duration(hours: 1))},
      ]), 200);
    }));
  });
  testWidgets('student cached sessions show a network banner until retry succeeds', (tester) async {
    cleanup(tester);
    var offline = false;
    await http.runWithClient(() async {
      await tester.pumpWidget(student('A'));
      await frames(tester);
      final dynamic state = tester.state(find.byType(MainScreen));
      expect(state.activeSessions.toString(), contains(secretA));
      offline = true;
      await state.fetchActiveSessions();
      await frames(tester);
      expect(find.text('Network error loading data. Showing cached view.'), findsOneWidget);
      expect(state.activeSessions.toString(), contains(secretA));
      offline = false;
      await tester.tap(find.text('Retry'));
      await frames(tester);
      expect(find.text('Network error loading data. Showing cached view.'), findsNothing);
      expect(state.activeSessions.toString(), contains('UPDATED-COURSE'));
      await tester.pumpWidget(const SizedBox.shrink());
      await tester.pump(const Duration(seconds: 11));
    }, () => MockClient((request) async {
      if (request.url.path != '/students/me/active-sessions') return http.Response('[]', 200);
      if (offline) return http.Response('{}', 503);
      final code = (await SharedPreferences.getInstance()).getKeys().isEmpty ? secretA : 'UPDATED-COURSE';
      return http.Response(jsonEncode([{'id': 'qa-session', 'course_code': code}]), 200);
    }));
  });
  testWidgets('student B cannot read A active sessions persisted by the actual dashboard',(tester) async {
    cleanup(tester);
    await http.runWithClient(() async {
      await tester.pumpWidget(student('A'));await frames(tester);
      final dynamic a=tester.state(find.byType(MainScreen));
      expect(a.activeSessions.toString(),contains(secretA));
      expect((await SharedPreferences.getInstance()).getKeys(),isNotEmpty);
      await tester.pumpWidget(const SizedBox.shrink());await tester.pump();
      await tester.pumpWidget(student('B'));await frames(tester);
      final dynamic b=tester.state(find.byType(MainScreen));
      expect(b.activeSessions.toString(),isNot(contains(secretA)));
      await tester.pumpWidget(const SizedBox.shrink());await tester.pump(const Duration(seconds:11));
    },()=>MockClient((r) async {
      if(r.url.path=='/students/me/active-sessions' && r.headers['Authorization']=='Bearer A') {
        return http.Response(jsonEncode([{'id':'A-session','course_code':secretA,'course_name':secretA,'class_group':'G1','is_open':true}]),200);
      }
      return http.Response('{}',503);
    }));
  });
  testWidgets('staff B with UUID coerced to zero cannot consume unowned legacy staff cache',(tester) async {
    cleanup(tester);
    SharedPreferences.setMockInitialValues({
      'cached_staff_0_timetable':jsonEncode([{'courseCode':secretA}]),
      'cached_staff_0_courses':jsonEncode([{'id':'A-course','course_code':secretA}]),
    });
    await http.runWithClient(() async {
      await tester.pumpWidget(staff('B'));await frames(tester);
      final dynamic b=tester.state(find.byType(StaffDashboard));
      expect(b.myTimetable.toString(),isNot(contains(secretA)));
      expect(b.myCourses.toString(),isNot(contains(secretA)));
      await tester.pumpWidget(const SizedBox.shrink());await tester.pump(const Duration(seconds:11));
    },()=>MockClient((r) async=>http.Response('{}',503)));
  });
  testWidgets('late disposed student A request cannot poison B active-session cache',(tester) async {
    cleanup(tester);
    final gate=Completer<http.Response>();
    await http.runWithClient(() async {
      await tester.pumpWidget(student('A'));await frames(tester);
      await tester.pumpWidget(const SizedBox.shrink());await tester.pump();
      gate.complete(http.Response(jsonEncode([{'id':'A-session','course_code':secretA,'course_name':secretA}]),200));
      await frames(tester);
      await tester.pumpWidget(student('B'));await frames(tester);
      final dynamic b=tester.state(find.byType(MainScreen));
      expect(b.activeSessions.toString(),isNot(contains(secretA)));
      await tester.pumpWidget(const SizedBox.shrink());await tester.pump(const Duration(seconds:11));
    },()=>MockClient((r) async {
      if(r.url.path=='/students/me/active-sessions' && r.headers['Authorization']=='Bearer A') return gate.future;
      return http.Response('{}',503);
    }));
  });
  testWidgets('staff scoped cache still restores its owner while another UUID-zero account stays empty',(tester) async {
    cleanup(tester);var offline=false;
    await http.runWithClient(() async {
      await tester.pumpWidget(staff('A'));await frames(tester);
      final dynamic a=tester.state(find.byType(StaffDashboard));
      expect(a.myCourses.toString(),contains(secretA));expect(a.myTimetable.toString(),contains(secretA));
      await tester.pumpWidget(const SizedBox.shrink());await tester.pump();offline=true;
      await tester.pumpWidget(staff('B'));await frames(tester);
      final dynamic b=tester.state(find.byType(StaffDashboard));
      expect(b.myCourses,isEmpty);expect(b.myTimetable,isEmpty);
      await tester.pumpWidget(const SizedBox.shrink());await tester.pump();
      await tester.pumpWidget(staff('A'));await frames(tester);
      final dynamic restored=tester.state(find.byType(StaffDashboard));
      expect(restored.myCourses.toString(),contains(secretA));expect(restored.myTimetable.toString(),contains(secretA));
      await tester.pumpWidget(const SizedBox.shrink());await tester.pump(const Duration(seconds:11));
    },()=>MockClient((r) async {
      if(offline || r.headers['Authorization']!='Bearer A') return http.Response('{}',503);
      if(r.url.path=='/lecturers/me/courses') return http.Response(jsonEncode([{'id':'A-course','course_code':secretA,'course_name':secretA}]),200);
      if(r.url.path=='/lecturers/me/timetable') return http.Response(jsonEncode([{'id':'A-meeting','course_id':'A-course','course_code':secretA,'course_name':secretA,'schedule_day':'Monday','schedule_start':'10:00','schedule_end':'12:00'}]),200);
      return http.Response('[]',200);
    }));
  });
}
