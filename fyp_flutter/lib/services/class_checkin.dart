/// Which open class a student's timetable slot is, and what the student may do with it.
///
/// Several classes can be open at once: a running Tutorial and the Practical after it (opened up to an hour early), or a
/// Lecture and a tutorial. A timetable slot is therefore matched to its own class by its meeting ID, never to "the first
/// open class of the course and group". A replacement class has no weekly slot; it is offered while the server says it is
/// running. Open-class maps come from `/students/me/active-sessions` (keys: meetingId, checkinState, alreadyCheckedIn,
/// courseCode, classGroup); slot maps from the student timetable (keys: meetingUuid, courseCode, classGroup).
library;

enum ClassCheckInState { notOpen, waiting, eligible, checkedIn, ended }

/// The server reports each class's state since the exact-class release; an older server sends none.
bool _serverHasStates(List<Map<String, dynamic>> open) => open.any((c) => c['checkinState'] != null);

/// The open class that IS this timetable slot, or null.
Map<String, dynamic>? openClassForSlot(Map<String, dynamic>? slot, List<Map<String, dynamic>> open) {
  if (slot == null || open.isEmpty) return null;
  final meeting = slot['meetingUuid']?.toString();
  if (meeting != null && meeting.isNotEmpty && _serverHasStates(open)) {
    for (final c in open) {
      if (c['meetingId']?.toString() == meeting) return c;
    }
    return null;
  }
  // An older server (no meeting or state per class) or a slot cached before this release: the old course + group match,
  // limited to a class that is not waiting for its start. The server lists running classes first.
  final group = slot['classGroup']?.toString() ?? 'All';
  for (final c in open) {
    final classGroup = c['classGroup']?.toString() ?? 'All';
    if (c['courseCode'] == slot['courseCode'] && (classGroup == 'All' || classGroup == group) && c['checkinState'] != 'waiting') {
      return c;
    }
  }
  return null;
}

/// A replacement (or older) class with no weekly slot that the student can check in to right now, or null.
Map<String, dynamic>? runningUnscheduledClass(List<Map<String, dynamic>> open) {
  for (final c in open) {
    if (c['meetingId'] == null && (c['checkinState'] == 'eligible' || c['checkinState'] == 'checked_in')) return c;
  }
  return null;
}

/// What the student may do. `slotStatus` is the timetable window ('before' | 'active' | 'after' | 'none'), used when there
/// is no open class, or when an older server sends no state.
ClassCheckInState checkInState(Map<String, dynamic>? openClass, String slotStatus) {
  if (openClass == null) return slotStatus == 'after' ? ClassCheckInState.ended : ClassCheckInState.notOpen;
  if (openClass['alreadyCheckedIn'] == true || openClass['checkinState'] == 'checked_in') return ClassCheckInState.checkedIn;
  switch (openClass['checkinState']) {
    case 'eligible':
      return ClassCheckInState.eligible;
    case 'waiting':
      return ClassCheckInState.waiting;
  }
  return slotStatus == 'active' ? ClassCheckInState.eligible : slotStatus == 'before' ? ClassCheckInState.waiting : ClassCheckInState.ended;
}
