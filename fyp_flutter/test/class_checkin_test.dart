// Active check-in selection uses exact IDs and display details from the same server session.
import 'package:flutter_test/flutter_test.dart';
import 'package:fyp_flutter/services/class_checkin.dart';

final now = DateTime.utc(2026, 12, 3, 13, 10);

Map<String, dynamic> open(
  String id, {
  String? meeting,
  String group = 'G1',
  String state = 'eligible',
  bool checked = false,
  bool replacement = false,
  String room = 'Tutorial room',
  String start = '2026-12-03T05:00:00Z',
  String end = '2026-12-03T06:00:00Z',
}) => {
  'sessionId': id,
  'meetingId': meeting,
  'courseCode': 'ST',
  'classGroup': group,
  'checkinState': state,
  'alreadyCheckedIn': checked,
  'isReplacement': replacement,
  'scheduledStart': start,
  'scheduledEnd': end,
  'room': room,
};

Map<String, dynamic> slot(String meeting, {String group = 'G1'}) => {
  'meetingUuid': meeting,
  'courseCode': 'ST',
  'classGroup': group,
};

void main() {
  final tutorial = open('tut', meeting: 'm-tut');
  final practical = open(
    'prac',
    meeting: 'm-prac',
    state: 'waiting',
    start: '2026-12-03T06:00:00Z',
    end: '2026-12-03T08:00:00Z',
  );

  test('each slot finds its own session, whatever the list order', () {
    for (final list in [
      [tutorial, practical],
      [practical, tutorial],
    ]) {
      expect(openClassForSlot(slot('m-tut'), list), same(tutorial));
      expect(openClassForSlot(slot('m-prac'), list), same(practical));
    }
  });

  test('a Lecture and a Tutorial of the same course stay separate', () {
    final lecture = open('lec', meeting: 'm-lec', group: 'All');
    expect(
      openClassForSlot(slot('m-lec', group: 'All'), [tutorial, lecture]),
      same(lecture),
    );
    expect(
      openClassForSlot(slot('m-tut'), [lecture, tutorial]),
      same(tutorial),
    );
  });

  test('an unmatched or ambiguous slot never inherits another session', () {
    expect(openClassForSlot(slot('m-other'), [tutorial, practical]), isNull);
    expect(
      openClassForSlot(slot('m-tut'), [
        tutorial,
        open('tut2', meeting: 'm-tut'),
      ]),
      isNull,
    );
    final cached = {'courseCode': 'ST', 'classGroup': 'G1', 'room': 'Old room'};
    expect(openClassForSlot(cached, [practical, tutorial]), isNull);
    final actual = primaryCheckInClass(cached, [practical, tutorial], now)!;
    final details = checkInClassDetails(actual);
    expect(details['room'], 'Tutorial room');
    expect(details['sessionId'], 'tut');
    expect(details['startTime'], '13:00');
  });

  test(
    'eligible replacement outranks matching weekly gate that is waiting',
    () {
      final replacement = open(
        'rep',
        replacement: true,
        room: 'Replacement room',
      );
      final selected = primaryCheckInClass(slot('m-prac'), [
        practical,
        replacement,
      ], now)!;
      final details = checkInClassDetails(selected);
      expect(details['sessionId'], 'rep');
      expect(details['group'], 'Replacement class');
      expect(details['room'], 'Replacement room');
      expect(details['startTime'], '13:00');
      expect(details['endTime'], '14:00');
      expect(liveCheckInState(selected, now), ClassCheckInState.eligible);
      expect(liveCheckInState(practical, now), ClassCheckInState.waiting);
    },
  );

  test(
    'staff-marked absence and leave are blocked without claiming check-in',
    () {
      final absent = open(
        'absent',
        meeting: 'm-tut',
        state: 'marked_absent',
        checked: true,
      );
      final present = open(
        'present',
        meeting: 'm-tut',
        state: 'checked_in',
        checked: true,
      );
      final leave = open(
        'leave',
        meeting: 'm-tut',
        state: 'recorded',
        checked: true,
      );
      expect(liveCheckInState(absent, now), ClassCheckInState.markedAbsent);
      expect(liveCheckInState(present, now), ClassCheckInState.checkedIn);
      expect(liveCheckInState(leave, now), ClassCheckInState.recorded);
    },
  );

  test('a server gate cannot start early or stay enabled past its own end', () {
    expect(liveCheckInState(tutorial, now), ClassCheckInState.eligible);
    expect(
      liveCheckInState(tutorial, DateTime.utc(2026, 12, 3, 12, 59)),
      ClassCheckInState.waiting,
    );
    expect(
      liveCheckInState(tutorial, DateTime.utc(2026, 12, 3, 14)),
      ClassCheckInState.ended,
    );
    expect(
      liveCheckInState({...tutorial, 'scheduledEnd': null}, now),
      ClassCheckInState.notOpen,
    );
  });

  test('older responses without an exact meeting and state fail safely', () {
    final legacy = {...tutorial, 'meetingId': null, 'checkinState': null};
    expect(openClassForSlot(slot('m-tut'), [legacy]), isNull);
    expect(liveCheckInState(legacy, now), ClassCheckInState.notOpen);
  });
}
