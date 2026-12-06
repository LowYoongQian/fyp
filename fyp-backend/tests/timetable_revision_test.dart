import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:google_fonts/google_fonts.dart';
import '../../fyp_flutter/lib/main.dart';
import '../../fyp_flutter/lib/screens/student/full_timetable_screen.dart';

void main() {
  testWidgets('changing week uses the rule active on that Malaysia date', (tester) async {
    GoogleFonts.config.allowRuntimeFetching = false;
    final previousOffset = ApiConfig.serverOffset;
    ApiConfig.serverOffset = DateTime.utc(2026, 11, 23, 2).difference(DateTime.now().toUtc());
    addTearDown(() => ApiConfig.serverOffset = previousOffset);
    final requested = <DateTime>[];
    List<Map<String, dynamic>> schedule(String course) => [{
      'courseName': course,
      'courseCode': 'S101',
      'day': 'Monday',
      'startTime': '10:00',
      'endTime': '12:00',
      'room': 'Synthetic room',
      'semester': {'id': 'QA', 'name': 'Synthetic Term', 'start_date': '2026-11-23', 'end_date': '2026-12-18'},
    }];
    await tester.pumpWidget(MaterialApp(home: FullTimetableScreen(
      schedule: schedule('Current rule'),
      onRefresh: () async => schedule('Current rule'),
      onWeek: (date) async {
        requested.add(date);
        return schedule('Revised rule');
      },
    )));
    await tester.pump();
    expect(find.textContaining('CURRENT RULE'), findsOneWidget);
    await tester.tap(find.byTooltip('Next week'));
    await tester.pump();
    expect(requested, [DateTime.utc(2026, 11, 30)]);
    expect(find.textContaining('REVISED RULE'), findsOneWidget);
    expect(find.textContaining('CURRENT RULE'), findsNothing);
    await tester.tap(find.text('Today'));
    await tester.pump();
    expect(find.textContaining('CURRENT RULE'), findsOneWidget);
  });

  testWidgets('dated classes follow the selected campus week and discard late responses', (tester) async {
    GoogleFonts.config.allowRuntimeFetching = false;
    final previousOffset = ApiConfig.serverOffset;
    ApiConfig.serverOffset = DateTime.utc(2026, 12, 7, 2).difference(DateTime.now().toUtc());
    addTearDown(() => ApiConfig.serverOffset = previousOffset);
    Future<void> showFrames() async {
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 350));
    }
    final week = DateTime.utc(2026, 12, 7);
    final requests = <DateTime, List<Completer<List<Map<String, dynamic>>>>>{};
    final term = {'id': 'QA', 'name': 'Synthetic Term', 'start_date': '2026-12-02', 'end_date': '2026-12-30'};
    final schedule = <Map<String, dynamic>>[{
      'meetingUuid': 'tutorial-meeting', 'courseName': 'Example Tutorial',
      'courseCode': 'QA101', 'group': 'Tutor', 'day': 'Monday',
      'startTime': '10:00', 'endTime': '11:00', 'room': 'Original Room', 'semester': term,
    }];
    Map<String, dynamic> change(String id, String start, String end, String room, String status, [String? parent]) => {
      'session_id': id, 'meeting_id': 'tutorial-meeting', 'course_code': 'QA101',
      'course_name': 'Example Tutorial', 'class_group': 'G1', 'role': 'Tutor',
      'room': room, 'status': status, 'start': start, 'end': end, 'semester': term,
      'replaces_session_id': parent,
    };
    final original = change('original', '2026-12-07T02:00:00Z', '2026-12-07T03:00:00Z', 'Original Room', 'cancelled');
    final withdrawn = change('withdrawn', '2026-12-13T12:00:00Z', '2026-12-13T13:00:00Z', 'Withdrawn Room', 'cancelled', 'original');
    final replacement = change('replacement', '2026-12-13T15:30:00Z', '2026-12-13T16:30:00Z', 'Overnight Room', 'scheduled', 'withdrawn');
    await tester.pumpWidget(MaterialApp(home: FullTimetableScreen(
      schedule: schedule,
      onRefresh: () async => schedule,
      onWeek: (_) async => schedule,
      onWeekChanges: (monday) {
        final request = Completer<List<Map<String, dynamic>>>();
        (requests[monday] ??= []).add(request);
        return request.future;
      },
    )));
    requests[week]!.single.complete([original, withdrawn, replacement, replacement]);
    await showFrames();
    expect(find.text('Cancelled'), findsOneWidget);
    expect(find.text('Original Room'), findsOneWidget);

    await tester.tap(find.byKey(const ValueKey('timetable-day-6')));
    await showFrames();
    expect(find.text('Replacement class'), findsNWidgets(2));
    expect(find.text('Cancelled'), findsOneWidget);
    expect(find.text('Overnight Room'), findsOneWidget);
    expect(find.text('12:30 AM (2026-12-14)'), findsOneWidget);

    final next = week.add(const Duration(days: 7));
    await tester.tap(find.byTooltip('Next week'));
    await showFrames();
    expect(find.text('Replacement class'), findsNothing);
    requests[next]!.single.complete([]);
    await showFrames();
    await tester.tap(find.byKey(const ValueKey('timetable-day-0')));
    await showFrames();
    expect(find.text('Original Room'), findsOneWidget);
    expect(find.text('Cancelled'), findsNothing);

    await tester.tap(find.byTooltip('Previous week'));
    await showFrames();
    await tester.tap(find.byTooltip('Next week'));
    await showFrames();
    requests[next]!.last.completeError(StateError('Synthetic read failure'));
    requests[week]!.last.complete([original, withdrawn, replacement]);
    await showFrames();
    expect(find.text('Timetable changes could not be loaded.'), findsOneWidget);
    expect(find.text('Cancelled'), findsNothing);
    expect(find.text('Original Room'), findsOneWidget);
  });
}
