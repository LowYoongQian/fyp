/// Selects check-in sessions from the server and keeps their display details with their IDs.
library;

enum ClassCheckInState {
  notOpen,
  waiting,
  eligible,
  checkedIn,
  markedAbsent,
  recorded,
  ended,
}

/// The open class that IS this timetable slot, or null.
Map<String, dynamic>? openClassForSlot(
  Map<String, dynamic>? slot,
  List<Map<String, dynamic>> open,
) {
  final meeting = slot?['meetingUuid']?.toString();
  if (meeting == null || meeting.isEmpty) return null;
  Map<String, dynamic>? match;
  for (final c in open) {
    if (c['meetingId']?.toString() != meeting) continue;
    if (match != null) return null;
    match = c;
  }
  return match;
}

Map<String, dynamic>? primaryCheckInClass(
  Map<String, dynamic>? slot,
  List<Map<String, dynamic>> open,
  DateTime now,
) {
  final matched = openClassForSlot(slot, open);
  if (matched != null &&
      liveCheckInState(matched, now) == ClassCheckInState.eligible) {
    return matched;
  }
  for (final c in open) {
    if (liveCheckInState(c, now) == ClassCheckInState.eligible) return c;
  }
  return matched ?? (open.isEmpty ? null : open.first);
}

DateTime? checkInCampusTime(Object? value) {
  final parsed = DateTime.tryParse(value?.toString() ?? '');
  if (parsed == null) return null;
  final utc = parsed.isUtc
      ? parsed
      : DateTime.utc(
          parsed.year,
          parsed.month,
          parsed.day,
          parsed.hour,
          parsed.minute,
          parsed.second,
        );
  return utc.add(const Duration(hours: 8));
}

String liveCheckInWindow(Map<String, dynamic> session, DateTime now) {
  final start = checkInCampusTime(session['scheduledStart']);
  final end = checkInCampusTime(session['scheduledEnd']);
  if (start == null || end == null || !end.isAfter(start)) return 'none';
  if (now.isBefore(start)) return 'before';
  return now.isBefore(end) ? 'active' : 'after';
}

Map<String, dynamic> checkInClassDetails(Map<String, dynamic> session) {
  String? clock(Object? value) {
    final time = checkInCampusTime(value);
    if (time == null) return null;
    return '${time.hour.toString().padLeft(2, '0')}:${time.minute.toString().padLeft(2, '0')}';
  }

  return {
    ...session,
    'startTime': clock(session['scheduledStart']),
    'endTime': clock(session['scheduledEnd']),
    'group': session['isReplacement'] == true
        ? 'Replacement class'
        : session['role'],
  };
}

ClassCheckInState liveCheckInState(Map<String, dynamic> session, DateTime now) {
  switch (session['checkinState']) {
    case 'marked_absent':
      return ClassCheckInState.markedAbsent;
    case 'checked_in':
      return ClassCheckInState.checkedIn;
    case 'recorded':
      return ClassCheckInState.recorded;
    case 'eligible':
      if (session['sessionId']?.toString().isNotEmpty != true ||
          session['isOpen'] == false ||
          session['alreadyCheckedIn'] == true) {
        return ClassCheckInState.notOpen;
      }
      return switch (liveCheckInWindow(session, now)) {
        'active' => ClassCheckInState.eligible,
        'before' => ClassCheckInState.waiting,
        'after' => ClassCheckInState.ended,
        _ => ClassCheckInState.notOpen,
      };
    case 'waiting':
      return ClassCheckInState.waiting;
    default:
      return ClassCheckInState.notOpen;
  }
}
