// Exact-class selection for student check-in (D-02): several classes can be open at once, so a timetable slot must find
// its own class, and the state must say whether the student can check in now. Open-class maps mirror what
// student_dashboard_screen builds from /students/me/active-sessions, in the server's order (running classes first).
import 'package:flutter_test/flutter_test.dart';
import 'package:fyp_flutter/services/class_checkin.dart';

Map<String, dynamic> open(String id, {String? meeting, String group = 'G1', String course = 'ST', String? state, bool checked = false}) => {
      'sessionId': id, 'meetingId': meeting, 'courseCode': course, 'classGroup': group,
      'checkinState': state ?? (checked ? 'checked_in' : 'eligible'), 'alreadyCheckedIn': checked,
    };

Map<String, dynamic> slot(String meeting, {String group = 'G1', String course = 'ST'}) =>
    {'meetingUuid': meeting, 'courseCode': course, 'classGroup': group};

void main() {
  // Bee's Tutorial G1 13:00-14:00 is running; Yong's Practical G1 14:00-16:00 was opened at 13:10.
  final tutorial = open('tut', meeting: 'm-tut', state: 'eligible');
  final practical = open('prac', meeting: 'm-prac', state: 'waiting');

  test('each slot finds its own class, whatever the list order', () {
    for (final list in [[tutorial, practical], [practical, tutorial]]) {
      expect(openClassForSlot(slot('m-tut'), list)?['sessionId'], 'tut');
      expect(openClassForSlot(slot('m-prac'), list)?['sessionId'], 'prac');
    }
  });

  test('waiting, eligible, checked in and ended are told apart', () {
    expect(checkInState(tutorial, 'active'), ClassCheckInState.eligible);
    expect(checkInState(practical, 'before'), ClassCheckInState.waiting);
    expect(checkInState(open('tut', meeting: 'm-tut', checked: true), 'active'), ClassCheckInState.checkedIn);
    expect(checkInState(null, 'after'), ClassCheckInState.ended);
    expect(checkInState(null, 'active'), ClassCheckInState.notOpen);
  });

  test('a Lecture and a tutorial of the same course stay separate', () {
    final lecture = open('lec', meeting: 'm-lec', group: 'All', state: 'eligible');
    final tutorialNext = open('tut2', meeting: 'm-tut2', state: 'waiting');
    expect(openClassForSlot(slot('m-lec'), [tutorialNext, lecture])?['sessionId'], 'lec');
    expect(openClassForSlot(slot('m-tut2'), [lecture, tutorialNext])?['sessionId'], 'tut2');
  });

  test('a slot whose class is not open matches nothing, even when another class of its group is open', () {
    expect(openClassForSlot(slot('m-other'), [tutorial, practical]), isNull);
  });

  test('a running replacement class (no weekly meeting) is offered; a waiting one is not', () {
    expect(runningUnscheduledClass([tutorial, open('rep', state: 'eligible')])?['sessionId'], 'rep');
    expect(runningUnscheduledClass([open('rep', state: 'waiting')]), isNull);
  });

  test('an older server (no meeting or state per class) keeps the old course and group match', () {
    final legacy = {'sessionId': 'old', 'meetingId': null, 'courseCode': 'ST', 'classGroup': 'G1', 'checkinState': null};
    expect(openClassForSlot(slot('m-tut'), [legacy])?['sessionId'], 'old');
    expect(checkInState(legacy, 'active'), ClassCheckInState.eligible);
    expect(checkInState(legacy, 'before'), ClassCheckInState.waiting);
  });

  test('a slot cached without its meeting never picks a class that is waiting for its start', () {
    final cached = {'courseCode': 'ST', 'classGroup': 'G1'};
    expect(openClassForSlot(cached, [practical, tutorial])?['sessionId'], 'tut');
  });
}
