#!/usr/bin/env python3
"""
test_storage_atomic.py — Slice 2(raw 원자쓰기 + write-ahead 4단계 + in_progress 복구) TDD 정답지

대상: scripts/storage.py 에 추가될 예정 함수들.
  - checkpoint_in_progress(con, unit, raw_path)  : write-ahead intent commit
  - checkpoint_done(con, unit)                   : status='done' UPDATE commit
  - checkpoint_skipped(con, unit) / checkpoint_failed(con, unit)
  - write_raw_atomic(path, data)                 : tempfile→fsync→os.replace 원자 생성
  - recover_unit(con, unit) -> str               : in_progress 복구 신호("reprocess"/"recall")

Slice 2 시점에는 위 함수들이 storage.py 에 아직 없으므로, 이 함수들을 호출하는 순간
AttributeError 로 실패(RED)하는 것이 정상이다. (storage 모듈 자체는 Slice 1 에서 import 가능.)

검증 범위(PLAN.md Slice 2 done 조건 + QA TC 6.4.1~6.4.5):
  - write-ahead intent 기록 (checkpoint_in_progress)
  - FR-4 4단계 순서: in_progress → raw 원자쓰기 → (staging UPSERT) → done (TC 6.4.1)
  - write_raw_atomic 파일 생성 + ensure_ascii=False 한글 보존
  - os.replace 직전 예외 시 최종 경로에 부분 파일 없음 (TC 6.4.4)
  - in_progress + raw 존재 → recover_unit "reprocess" (TC 6.4.2, MCC=0 근거)
  - in_progress + raw 부재 → recover_unit "recall" (TC 6.4.3, 재호출 근거)
  - done commit 실패(OperationalError) → status='in_progress' 잔존 (TC 6.4.5)

모든 테스트는 AAA(Arrange-Act-Assert) 패턴을 따른다.

주의(C 확장 immutable 한계):
  sqlite3.Connection 은 monkeypatch.setattr(sqlite3.Connection, "commit", ...) 가 불가능하다.
  commit 실패 주입은 connection 을 감싸는 프록시(_ConProxy + commit 오버라이드)로 한다.
  (Slice 1 test_bulk_insert_2620_rows 의 _ConProxy 패턴 재사용.)
"""
import json
import os
import sqlite3

import pytest

# storage 는 conftest.py 가 sys.path 에 추가한 scripts/ 에서 import.
# 모듈 자체는 Slice 1 에서 존재하므로 import 는 성공한다.
# Slice 2 함수(checkpoint_in_progress 등)는 아직 없어 호출 시 AttributeError → RED.
import storage


# ===========================================================================
# 공통 헬퍼 — job_checkpoint 행 조회 / 단위 정의
# ===========================================================================
def _sample_unit():
    """테스트용 재무 단위(7축). 미사용 축은 '' 규약."""
    # endpoint=fnlttSinglAcntAll, corp=삼성, 2023 사업보고서, CFS. 날짜축은 미사용.
    return storage.Unit(
        endpoint="fnlttSinglAcntAll",
        corp_code="00126380",
        bsns_year="2023",
        reprt_code="11011",
        fs_div="CFS",
    )


def _checkpoint_row(con, unit):
    """해당 7축 단위의 job_checkpoint 행을 dict 로 반환(없으면 None)."""
    cur = con.execute(
        "SELECT status, raw_path, updated_at FROM job_checkpoint "
        "WHERE endpoint=? AND corp_code=? AND bsns_year=? AND reprt_code=? "
        "AND fs_div=? AND bgn_de=? AND end_de=?",
        tuple(unit),
    )
    row = cur.fetchone()
    if row is None:
        return None
    return {"status": row[0], "raw_path": row[1], "updated_at": row[2]}


# ===========================================================================
# 1. checkpoint_in_progress — write-ahead intent 기록 (FR-4 1단계)
# ===========================================================================
def test_checkpoint_in_progress_writes_intent(tmp_db, tmp_path):
    """checkpoint_in_progress 후 job_checkpoint 에 status='in_progress' + raw_path 가 기록된다."""
    # Arrange: 단위 + 예정 raw 경로(아직 파일 생성 전, intent 만 기록).
    unit = _sample_unit()
    raw_path = str(tmp_path / "raw" / "fnlttSinglAcntAll" / "00126380_2023_11011_CFS.json")

    # Act: write-ahead intent commit.
    storage.checkpoint_in_progress(tmp_db, unit, raw_path)

    # Assert: 행 존재 + status='in_progress' + raw_path 일치 + updated_at 기록됨.
    row = _checkpoint_row(tmp_db, unit)
    assert row is not None, "checkpoint_in_progress 후 job_checkpoint 행이 존재해야 한다"
    assert row["status"] == "in_progress"
    assert row["raw_path"] == raw_path
    assert row["updated_at"], "updated_at(write-ahead 시각)이 기록돼야 한다"


# ===========================================================================
# 2. write-ahead 4단계 순서 + 중간상태 (TC 6.4.1)
# ===========================================================================
def test_four_step_order(tmp_db, tmp_path, fx_financials_rows):
    """
    TC 6.4.1: 단위 적재 4단계가 순서대로 일어나며, 각 단계 직후 CP 상태가 전이된다.
      1) checkpoint_in_progress + raw_path commit → CP=in_progress
      2) write_raw_atomic                          → raw 파일 원자 생성
      3) upsert_financials (staging UPSERT)        → stage 행 적재
      4) checkpoint_done commit                    → CP=done
    각 단계 사이에서 중간상태(in_progress)와 종결상태(done)를, 그리고 commit 시점을 검증한다.
    """
    # Arrange: 단위 + raw 경로 + 적재할 stage rows.
    unit = _sample_unit()
    raw_dir = tmp_path / "raw" / "fnlttSinglAcntAll"
    raw_path = raw_dir / "00126380_2023_11011_CFS.json"
    raw_dir.mkdir(parents=True, exist_ok=True)
    rows = fx_financials_rows
    payload = {"status": "000", "list": rows}

    # Act + Assert (1단계): in_progress intent commit 직후 CP=in_progress.
    storage.checkpoint_in_progress(tmp_db, unit, str(raw_path))
    row_after_step1 = _checkpoint_row(tmp_db, unit)
    assert row_after_step1["status"] == "in_progress", "1단계 후 CP=in_progress 여야 한다"
    # commit 시점 검증: 별도 connection 에서도 보여야 한다(write-ahead 가 commit 됐다는 증거).
    con2 = storage.connect(tmp_path / "dart.sqlite")
    assert (
        _checkpoint_row(con2, unit)["status"] == "in_progress"
    ), "checkpoint_in_progress 는 commit 되어 타 connection 에서 보여야 한다"
    con2.close()

    # Act + Assert (2단계): raw 원자쓰기 후 파일이 최종 경로에 존재. 아직 CP=in_progress.
    storage.write_raw_atomic(raw_path, payload)
    assert raw_path.exists(), "2단계 후 raw 파일이 최종 경로에 존재해야 한다"
    assert (
        _checkpoint_row(tmp_db, unit)["status"] == "in_progress"
    ), "2단계(raw 쓰기) 후에도 done 전까지는 CP=in_progress 여야 한다"

    # Act + Assert (3단계): staging UPSERT 후 stage 행 적재. 아직 CP=in_progress.
    storage.upsert_financials(tmp_db, rows)
    stage_count = tmp_db.execute(
        "SELECT COUNT(*) FROM financials_stage WHERE corp_code=? AND fs_div=?",
        (unit.corp_code, unit.fs_div),
    ).fetchone()[0]
    assert stage_count == len(rows), "3단계 후 stage 행이 적재돼야 한다"
    assert (
        _checkpoint_row(tmp_db, unit)["status"] == "in_progress"
    ), "3단계(UPSERT) 후에도 done commit 전까지 CP=in_progress 여야 한다"

    # Act + Assert (4단계): done commit 후 CP=done. 타 connection 에서도 보여야 한다.
    storage.checkpoint_done(tmp_db, unit)
    assert _checkpoint_row(tmp_db, unit)["status"] == "done", "4단계 후 CP=done 이어야 한다"
    con3 = storage.connect(tmp_path / "dart.sqlite")
    assert (
        _checkpoint_row(con3, unit)["status"] == "done"
    ), "checkpoint_done 은 commit 되어 타 connection 에서 보여야 한다"
    con3.close()


# ===========================================================================
# 3. write_raw_atomic — 파일 생성 + ensure_ascii=False 한글 보존
# ===========================================================================
def test_write_raw_atomic_creates_file(tmp_path):
    """write_raw_atomic 후 path 에 파일이 존재하고, json 내용이 일치한다(한글 보존)."""
    # Arrange: 한글 포함 payload + 최종 경로.
    data = {
        "status": "000",
        "corp_name": "삼성전자",
        "report_nm": "사업보고서(2023.12)",
        "list": [{"account_nm": "자산총계", "thstrm_amount": "455905980000000"}],
    }
    path = tmp_path / "raw" / "company" / "00126380.json"
    path.parent.mkdir(parents=True, exist_ok=True)

    # Act: 원자 쓰기.
    storage.write_raw_atomic(path, data)

    # Assert: 파일 존재 + 역직렬화 시 원본과 동일 + 한글이 escape 없이 보존(ensure_ascii=False).
    assert path.exists(), "write_raw_atomic 후 최종 경로에 파일이 존재해야 한다"
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded == data, "역직렬화 결과가 원본 dict 와 동일해야 한다"
    raw_text = path.read_text(encoding="utf-8")
    assert "삼성전자" in raw_text, "ensure_ascii=False 로 한글이 그대로 보존돼야 한다"
    assert "\\uc0bc" not in raw_text, "한글이 \\uXXXX 로 escape 되면 안 된다(ensure_ascii=False)"


# ===========================================================================
# 4. write_raw_atomic — os.replace 직전 예외 시 부분 파일 없음 (TC 6.4.4)
# ===========================================================================
def test_write_raw_atomic_no_partial_on_failure(tmp_path, monkeypatch):
    """
    TC 6.4.4: write 도중(os.replace 직전) 예외가 나면 최종 path 에 부분 파일이 남지 않는다.
    os.replace 를 monkeypatch 로 가로채 예외를 주입 → tmp 파일은 생길 수 있어도
    최종 경로는 절대 생성되지 않는다(원자성: 부분 쓰기가 최종 경로로 노출되지 않음).
    """
    # Arrange: 최종 경로(아직 부재) + os.replace 에 예외 주입.
    path = tmp_path / "raw" / "company" / "00126380.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"status": "000", "corp_name": "삼성전자"}

    def _boom(src, dst):
        # os.replace 직전까지(tempfile 생성·flush·fsync)는 정상 수행되고,
        # 최종 rename 단계에서만 실패시켜 "부분 파일이 최종 경로로 노출되지 않음"을 검증한다.
        raise OSError("simulated replace failure before atomic rename")

    monkeypatch.setattr(os, "replace", _boom)

    # Act + Assert: 예외가 전파되며, 최종 경로에는 부분 파일이 생성되지 않는다.
    with pytest.raises(OSError):
        storage.write_raw_atomic(path, data)

    assert not path.exists(), (
        "os.replace 실패 시 최종 경로에 부분 파일이 남으면 안 된다(원자성). "
        "tmp 파일만 잔존하거나 정리돼야 한다."
    )


# ===========================================================================
# 5. recover_unit — in_progress + raw 존재 → "reprocess" (TC 6.4.2)
# ===========================================================================
def test_recover_in_progress_with_raw_reprocess(tmp_db, tmp_path):
    """
    TC 6.4.2: in_progress 단위인데 raw_path 파일이 존재하면 recover_unit 은 "reprocess" 를 반환.
    → API 재호출 없이(MCC=0) raw 에서 2~4단계만 재수행한다는 신호.
    """
    # Arrange: in_progress intent 기록 + raw 파일을 실제로 생성(crash 직전 raw 까지 완료된 상태).
    unit = _sample_unit()
    raw_path = tmp_path / "raw" / "fnlttSinglAcntAll" / "00126380_2023_11011_CFS.json"
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    storage.checkpoint_in_progress(tmp_db, unit, str(raw_path))
    storage.write_raw_atomic(raw_path, {"status": "000", "list": []})
    assert raw_path.exists()  # 전제 보강: raw 파일이 실제로 존재

    # Act: 복구 신호 조회.
    signal = storage.recover_unit(tmp_db, unit)

    # Assert: raw 가 있으므로 재호출 없이 reprocess.
    assert signal == "reprocess", "in_progress + raw 존재 → reprocess(MCC=0) 여야 한다"


# ===========================================================================
# 6. recover_unit — in_progress + raw 부재 → "recall" (TC 6.4.3)
# ===========================================================================
def test_recover_in_progress_no_raw_recall(tmp_db, tmp_path):
    """
    TC 6.4.3: in_progress 단위인데 raw_path 파일이 없으면(1단계 직후 사망) recover_unit 은 "recall".
    → API 를 다시 호출(MCC=1)해 1단계부터 재수행한다는 신호.
    """
    # Arrange: in_progress intent 만 기록하고 raw 파일은 만들지 않는다(write-ahead 직후 crash).
    unit = _sample_unit()
    raw_path = tmp_path / "raw" / "fnlttSinglAcntAll" / "00126380_2023_11011_CFS.json"
    storage.checkpoint_in_progress(tmp_db, unit, str(raw_path))
    assert not raw_path.exists()  # 전제 보강: raw 파일이 없음

    # Act: 복구 신호 조회.
    signal = storage.recover_unit(tmp_db, unit)

    # Assert: raw 가 없으므로 API 재호출 신호.
    assert signal == "recall", "in_progress + raw 부재 → recall(재호출) 이어야 한다"


# ===========================================================================
# 7. checkpoint_done commit 실패(OperationalError) → in_progress 잔존 (TC 6.4.5)
# ===========================================================================
def test_done_commit_failure_leaves_in_progress(tmp_db, tmp_path):
    """
    TC 6.4.5: checkpoint_done 내부 commit 이 OperationalError(SQLite 잠금)로 실패하면
    status 가 'done' 으로 전이되지 않고 'in_progress' 로 남는다(안전 측 실패).
    다음 실행에서 재처리되도록 보장.

    sqlite3.Connection 은 C 확장 immutable 타입이라 monkeypatch.setattr(sqlite3.Connection,...)
    가 불가능하다. commit 만 실패시키는 프록시(_ConProxy + commit 오버라이드)로 주입한다.
    (Slice 1 test_bulk_insert_2620_rows 의 _ConProxy 패턴 참고.)
    """
    # Arrange: 먼저 in_progress 상태를 정상 기록(실제 tmp_db 로 commit).
    unit = _sample_unit()
    raw_path = str(tmp_path / "raw" / "fnlttSinglAcntAll" / "00126380_2023_11011_CFS.json")
    storage.checkpoint_in_progress(tmp_db, unit, raw_path)
    assert _checkpoint_row(tmp_db, unit)["status"] == "in_progress"

    # commit 만 OperationalError 로 실패시키는 프록시. 나머지 호출은 실제 con 에 위임.
    class _CommitFailProxy:
        def __init__(self, con):
            self._con = con

        def commit(self):
            # SQLite 잠금 상황을 모사: done 전이 직전 commit 이 실패한다.
            raise sqlite3.OperationalError("database is locked (simulated)")

        def __getattr__(self, name):
            # commit 외 모든 속성/메서드는 실제 connection 에 위임.
            return getattr(self._con, name)

    proxy = _CommitFailProxy(tmp_db)

    # Act + Assert: checkpoint_done 의 commit 이 실패해 OperationalError 가 전파된다.
    with pytest.raises(sqlite3.OperationalError):
        storage.checkpoint_done(proxy, unit)

    # Assert: commit 실패로 'done' 전이가 롤백/미반영 → 실제 영속 상태는 여전히 in_progress.
    #   별도 connection 으로 디스크 상태를 확인해 commit 안 된 변경이 보이지 않음을 검증.
    con_check = storage.connect(tmp_path / "dart.sqlite")
    row = _checkpoint_row(con_check, unit)
    con_check.close()
    assert row is not None, "단위 행 자체는(in_progress 로) 존재해야 한다"
    assert row["status"] == "in_progress", (
        "done commit 실패 시 status 는 in_progress 로 남아야 한다(안전 측 실패). "
        "done 으로 전이되면 미적재 단위가 완료로 오인된다."
    )
