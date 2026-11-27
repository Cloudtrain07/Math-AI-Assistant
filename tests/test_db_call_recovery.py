from types import SimpleNamespace

import pytest

from core.call_accounting import TurnCallRecorder
from core.db.usage_store import DbUsageStore
from db_support import db_database, mysql_params  # noqa: F401

DATE = '2026-11-27'


def test_recovery_settles_observed_usage_once_and_preserves_unknown(db_database):
    store = DbUsageStore(db_database)
    recorder = TurnCallRecorder('user1', DATE, turn_id='generation-1', durable_store=store)
    known = recorder.note_request('summary', 'provider', 'model')
    known.set_usage(SimpleNamespace(prompt_tokens=4, completion_tokens=6, total_tokens=10))
    unknown = recorder.note_request('answer', 'provider', 'model')
    assert store.count_calls(DATE) == 0
    assert store.recover_pending() == 1
    assert store.recover_pending() == 0
    assert store.get_used(DATE, 'user1') == 10
    assert store.get_total(DATE) == 10
    assert store.count_calls(DATE) == 1
    row = db_database.query_one('SELECT * FROM model_calls WHERE call_id=%s', (known.call_id,))
    assert (row['turn_id'], row['status'], row['total_tokens']) == ('generation-1', 'interrupted', 10)
    journal = db_database.query_one('SELECT * FROM model_call_journal WHERE call_id=%s', (unknown.call_id,))
    assert journal['state'] == 'prepared' and journal['total_tokens'] is None
    assert store.settle_turn(DATE, 'user1', [known, unknown])['added_tokens'] == 0
    assert store.count_calls(DATE) == 1


def test_recovery_retries_failed_settlement_with_original_call_id(db_database):
    store = DbUsageStore(db_database)
    recorder = TurnCallRecorder('user1', DATE, turn_id='retry-turn', durable_store=store)
    call = recorder.note_request('answer', 'p', 'm')
    call.set_usage(SimpleNamespace(prompt_tokens=2, completion_tokens=3, total_tokens=None))
    call.status = 'completed'
    call.persist()
    with pytest.raises(RuntimeError):
        store.settle_turn(DATE, 'user1', [call], _fail_after_calls=True)
    assert store.get_total(DATE) == 0
    assert store.count_calls(DATE) == 0
    assert store.recover_pending() == 1
    assert store.get_total(DATE) == 5
    assert store.recover_pending() == 0
    row = db_database.query_one('SELECT * FROM model_calls WHERE call_id=%s', (call.call_id,))
    assert row['turn_id'] == 'retry-turn' and row['status'] == 'completed'


def test_confirmed_no_usage_and_unsent_stay_distinct(db_database):
    store = DbUsageStore(db_database)
    recorder = TurnCallRecorder('user1', DATE, durable_store=store)
    confirmed = recorder.note_request('summary', 'p', 'm')
    confirmed.mark_confirmed()
    confirmed.status = 'failed'
    confirmed.persist()
    unsent = recorder.note_request('retry', 'p', 'm')
    store.settle_turn(DATE, 'user1', [confirmed, unsent])
    assert store.count_calls(DATE) == 1
    assert store.get_total(DATE) == 0
    assert store.recover_pending() == 0


def test_recovery_records_confirmed_unknown_without_guessing_usage(db_database):
    store = DbUsageStore(db_database)
    recorder = TurnCallRecorder('user1', DATE, turn_id='confirmed-no-usage', durable_store=store)
    call = recorder.note_request('answer', 'p', 'm')
    call.mark_confirmed()
    assert store.recover_pending() == 1
    row = db_database.query_one('SELECT * FROM model_calls WHERE call_id=%s', (call.call_id,))
    assert (row['turn_id'], row['status'], row['total_tokens']) == ('confirmed-no-usage', 'interrupted', None)
    assert store.get_total(DATE) == 0
    assert store.recover_pending() == 0
