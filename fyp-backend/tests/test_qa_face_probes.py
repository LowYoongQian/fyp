"""QA probes (2026-12-02): document CURRENT behaviour of suspected weaknesses.

Each assertion encodes what the code does today, so a later fix makes the probe fail on purpose and the
finding can be closed. Synthetic DB and synthetic vectors only; inference and storage are test doubles.
"""
import struct
from datetime import timedelta

import pytest

from test_postgres_routes import qa_engine, pg, call, attendance_context  # noqa: F401  (fixtures)

MATCH = struct.pack('512f', *([1.0] * 512))
OTHER = struct.pack('512f', *([1.0] * 256 + [-1.0] * 256))  # cosine distance 1.0


def _checkin_setup(pg, monkeypatch, live_vector, issued_ago):
    from routers import sessions
    from db.models import FaceEmbedding, CheckinChallenge
    from utils.timeutil import utcnow
    student, lesson = attendance_context(pg)
    pg[0].add(FaceEmbedding(student_id=student.id, embedding=MATCH, is_active=True)); pg[0].commit()
    token = call(pg, 'POST', f'/sessions/{lesson.id}/checkin-challenge', role='enrolled')['challenge_token']
    row = pg[0].query(CheckinChallenge).one(); row.issued_at = utcnow() - issued_ago; pg[0].commit()
    monkeypatch.setattr(sessions, 'extract_live_embedding', lambda _: live_vector)
    monkeypatch.setattr(sessions, 'verify_network', lambda **_: (True, 'Synthetic network boundary'))
    body = dict(wifi_ssid='QA', image_base64='synthetic', challenge_token=token, liveness_passed=True)
    return lesson, body


def test_mismatch_response_no_longer_discloses_distance_or_threshold(pg, monkeypatch, caplog):
    """FR-04 (fixed 2026-12-02, was QA-SEC-01): a rejected check-in is still 403 and still carries the phrase the installed
    app maps to "Face Match Failed" (fyp_flutter/lib/services/student_errors.dart), but no matching numbers. The distance
    stays in the server log for diagnosis; no embedding or image is logged."""
    import logging
    import re
    from db.models import AttendanceRecord
    lesson, body = _checkin_setup(pg, monkeypatch, OTHER, timedelta(seconds=3))
    with caplog.at_level(logging.INFO, logger='routers.sessions'):
        response = pg[1].post(f'/sessions/{lesson.id}/attend', json=body, headers=pg[2]['enrolled'])
    assert response.status_code == 403
    detail = response.json()['detail']
    assert 'identity could not be verified' in detail.lower() and 'face' in detail.lower()
    assert 'distance' not in detail.lower() and 'threshold' not in detail.lower() and not re.search(r'\d', detail)
    assert pg[0].query(AttendanceRecord).count() == 0
    logged = caplog.text
    assert 'distance 1.000' in logged and 'threshold 0.4' in logged
    assert 'synthetic' not in logged   # the submitted image payload is never logged


def test_unexpected_matching_error_returns_a_safe_500(pg, monkeypatch, caplog):
    """FR-10: a corrupt stored template makes matching raise. The reply stays a failure (500, nothing recorded) but carries
    no exception text; the exception type and traceback go to the server log only."""
    import logging
    from db.models import AttendanceRecord, FaceEmbedding
    lesson, body = _checkin_setup(pg, monkeypatch, MATCH, timedelta(seconds=3))
    pg[0].query(FaceEmbedding).update({'embedding': b'\x00\x01\x02'}); pg[0].commit()   # not a whole float vector
    with caplog.at_level(logging.ERROR, logger='routers.sessions'):
        response = pg[1].post(f'/sessions/{lesson.id}/attend', json=body, headers=pg[2]['enrolled'])
    assert response.status_code == 500
    detail = response.json()['detail']
    assert 'unpack' not in detail and 'error:' not in detail.lower() and 'struct' not in detail.lower()
    assert 'unavailable' in detail.lower()   # the installed app shows "unavailable" messages verbatim, not as a face mismatch
    assert pg[0].query(AttendanceRecord).count() == 0
    assert 'error' in caplog.text.lower() and 'unpack' in caplog.text


def test_probe_checkin_challenges_have_no_issue_quota(pg):
    """QA-SEC-02: unlike the self-test (5 per 10 min), check-in challenges can be re-issued without limit."""
    student, lesson = attendance_context(pg)
    from db.models import FaceEmbedding
    pg[0].add(FaceEmbedding(student_id=student.id, embedding=MATCH, is_active=True)); pg[0].commit()
    codes = [pg[1].post(f'/sessions/{lesson.id}/checkin-challenge', headers=pg[2]['enrolled']).status_code for _ in range(25)]
    assert codes == [200] * 25


def test_probe_fast_completion_is_flagged_but_still_recorded(pg, monkeypatch):
    """QA-FUN-03: liveness_suspicious (<800 ms) is stored but never blocks attendance."""
    from db.models import AttendanceRecord
    lesson, body = _checkin_setup(pg, monkeypatch, MATCH, timedelta(milliseconds=100))
    call(pg, 'POST', f'/sessions/{lesson.id}/attend', body, role='enrolled')
    record = pg[0].query(AttendanceRecord).one()
    assert record.liveness_suspicious is True and record.status == 'present'


def test_probe_photo_cleanup_retries_until_storage_delete_succeeds(pg, monkeypatch):
    """Photo owed-delete protocol: a storage outage leaves a tombstone; the next retry deletes and forgets it."""
    from routers import face_enrolment
    from db.models import FacePhotoCleanup
    db = pg[0]
    deleted = []
    face_enrolment.owe_photo(db, 'qa/synthetic.jpg'); db.commit()
    def outage(key):
        raise RuntimeError('synthetic storage outage')
    monkeypatch.setattr(face_enrolment.face_photos, 'delete', outage)
    assert face_enrolment.settle_photo(db, 'qa/synthetic.jpg') is False
    assert [r.object_key for r in db.query(FacePhotoCleanup).all()] == ['claimed:qa/synthetic.jpg']
    monkeypatch.setattr(face_enrolment.face_photos, 'delete', deleted.append)
    face_enrolment.settle_due_photos(db)
    assert deleted == ['qa/synthetic.jpg'] and db.query(FacePhotoCleanup).count() == 0


def test_probe_failed_upload_never_attaches_and_owes_delete(pg, monkeypatch):
    """stage_photo: upload error -> no key returned, delete attempted (object may exist despite the error)."""
    from routers import face_enrolment
    from db.models import FacePhotoCleanup
    db = pg[0]
    deleted = []
    monkeypatch.setattr(face_enrolment.face_photos, 'make_photo', lambda _: b'jpeg')
    monkeypatch.setattr(face_enrolment.face_photos, 'upload', lambda *_: (_ for _ in ()).throw(TimeoutError()))
    monkeypatch.setattr(face_enrolment.face_photos, 'delete', deleted.append)
    student, _ = attendance_context(pg)
    assert face_enrolment.stage_photo(db, student.id, 'synthetic') is None
    assert len(deleted) == 1 and deleted[0].startswith(f'{student.id}/')
    assert db.query(FacePhotoCleanup).count() == 0

