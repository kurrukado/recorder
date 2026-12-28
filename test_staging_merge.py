import sys
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import staging_queue  # noqa: E402
import supabase_sync  # noqa: E402


class StagingMergeTests(unittest.TestCase):
    def test_delete_recordings_from_supabase_chunks_by_50(self):
        filenames = [f"alice_part{i}.mp4" for i in range(60)]
        ok_res = MagicMock(status_code=204, text="")
        ok_res.__enter__.return_value = ok_res
        ok_res.__exit__.return_value = False

        with patch.object(supabase_sync, "SUPABASE_KEY", "test-key"), \
             patch("requests.delete", return_value=ok_res) as mock_del, \
             patch("supabase_sync.delete_thumbnails_from_supabase", return_value=True) as mock_del_thumbs:
            ok = supabase_sync.delete_recordings_from_supabase("alice", filenames)

        self.assertTrue(ok)
        self.assertEqual(mock_del.call_count, 2)
        first_url = mock_del.call_args_list[0][0][0]
        second_url = mock_del.call_args_list[1][0][0]
        self.assertIn("alice_part0.mp4", first_url)
        self.assertIn("alice_part49.mp4", first_url)
        self.assertNotIn("alice_part50.mp4", first_url)
        self.assertIn("alice_part50.mp4", second_url)
        self.assertIn("alice_part59.mp4", second_url)
        mock_del_thumbs.assert_called_once()

    def _run_package_with_mocks(self, manifest, *, sync_return=True, deleted_fids=None):
        mock_lock = MagicMock()
        mock_lock.acquire.return_value = True
        patches = [
            patch("staging_queue._get_user_staging_lock", return_value=mock_lock),
            patch("gdrive_manager.get_access_token", return_value="fake_tok"),
            patch("staging_queue.find_staging_folder", return_value=("st_u1", "st_root")),
            patch("staging_queue.get_staging_manifest", return_value=manifest),
            patch("gdrive_manager.download_file_from_drive", return_value=True),
            patch("staging_queue._normalize_segment_resolutions", side_effect=lambda files, _d: files),
            patch("recorder_core.concat_mp4_segments", side_effect=lambda _segs, out: out),
            patch("auto_h264.ensure_h264", side_effect=lambda p: p),
            patch("auto_h264.upscale_to_1080p_if_needed", side_effect=lambda p: p),
            patch("staging_queue.validate_playable_video", return_value=(True, "ok", 1200.0)),
            patch("auto_h264.extract_middle_thumbnail", return_value=None),
            patch("gdrive_manager.find_or_create_folder", return_value="main_fid"),
            patch("gdrive_manager.upload_file_to_drive", return_value="merged_drive_fid"),
            patch("supabase_sync.sync_recording_to_supabase", return_value=sync_return),
            patch("gdrive_manager.delete_file_drive", side_effect=(lambda fid, access_token=None: deleted_fids.append(fid)) if deleted_fids is not None else None),
            patch("supabase_sync.delete_recordings_from_supabase", return_value=True),
            patch("staging_queue._list_staging_mp4s", return_value=[]),
            patch("os.makedirs"),
            patch("os.path.getsize", return_value=500 * 1024),
            patch("os.path.exists", side_effect=lambda p: not str(p).endswith(".jpg")),
            patch("os.remove"),
            patch("shutil.rmtree"),
        ]
        with ExitStack() as stack:
            entered = [stack.enter_context(p) for p in patches]
            res = staging_queue.package_and_publish_queue("alice", access_token="fake_tok")
            return res, entered[14], entered[15]

    def test_force_merge_runs_immediately_and_preserves_old_files_when_supabase_fails(self):
        manifest = {
            "user": "alice",
            "segments": [
                {"filename": "alice_2026-11-20_12-00-00_full.mp4", "file_id": "fid_1", "duration": 600.0},
                {"filename": "alice_2026-11-20_12-00-00_part2.mp4", "file_id": "fid_2", "duration": 600.0},
            ],
            "last_live_time": int(time.time()),
            "force_merge": True,
            "manifest_file_id": "mfid_1",
        }

        folders_resp = MagicMock(status_code=200)
        folders_resp.json.return_value = {"files": [{"id": "st_u1", "name": "alice"}]}
        folders_resp.__enter__.return_value = folders_resp
        folders_resp.__exit__.return_value = False

        with patch("gdrive_manager.get_access_token", return_value="fake_tok"), \
             patch("gdrive_manager.find_or_create_folder", return_value="root_fid"), \
             patch("requests.get", return_value=folders_resp), \
             patch("staging_queue.get_staging_manifest", return_value=manifest), \
             patch("recorder_core.check_live_status") as mock_live, \
             patch("staging_queue.package_and_publish_queue", return_value={"ok": True}) as mock_pkg:
            flushed = staging_queue.check_and_flush_idle_queues(access_token="fake_tok")
            self.assertEqual(flushed, ["alice"])
            mock_live.assert_not_called()
            mock_pkg.assert_called_once_with("alice", access_token="fake_tok")

        # If Supabase sync fails, old files on Drive and DB MUST NOT be deleted
        fail_res, mock_drive_del_fail, mock_sb_del_fail = self._run_package_with_mocks(manifest, sync_return=False)
        self.assertFalse(fail_res.get("ok"))
        self.assertEqual(fail_res.get("filename"), "alice_2026-11-20_12-00-00_merged.mp4")
        mock_drive_del_fail.assert_not_called()
        mock_sb_del_fail.assert_not_called()

        # When Supabase sync succeeds, old Drive files and old DB rows are deleted cleanly
        deleted_fids = []
        ok_res, _, mock_sb_del_ok = self._run_package_with_mocks(manifest, sync_return=True, deleted_fids=deleted_fids)
        self.assertTrue(ok_res.get("ok"))
        self.assertEqual(ok_res.get("filename"), "alice_2026-11-20_12-00-00_merged.mp4")
        mock_sb_del_ok.assert_called_once()
        self.assertEqual(
            sorted(mock_sb_del_ok.call_args[0][1]),
            ["alice_2026-11-20_12-00-00_full.mp4", "alice_2026-11-20_12-00-00_part2.mp4"],
        )
        self.assertIn("fid_1", deleted_fids)
        self.assertIn("fid_2", deleted_fids)
        self.assertNotIn("merged_drive_fid", deleted_fids)

    def test_supabase_headers_omit_bearer_for_opaque_secret_key(self):
        with patch.object(supabase_sync, "SUPABASE_KEY", "sb_secret_test_key"):
            headers = supabase_sync.get_supabase_headers()
        self.assertEqual(headers["apikey"], "sb_secret_test_key")
        self.assertNotIn("Authorization", headers)

        with patch.object(supabase_sync, "SUPABASE_KEY", "eyJ.jwt.token"):
            jwt_headers = supabase_sync.get_supabase_headers()
        self.assertEqual(jwt_headers["Authorization"], "Bearer eyJ.jwt.token")

    def test_only_force_merge_ignores_idle_queues(self):
        idle_manifest = {
            "user": "bob",
            "segments": [{"filename": "bob_part1.mp4", "file_id": "f1", "duration": 300.0}],
            "last_live_time": 0,
            "force_merge": False,
        }
        folders_resp = MagicMock(status_code=200)
        folders_resp.json.return_value = {"files": [{"id": "st_bob", "name": "bob"}]}
        folders_resp.__enter__.return_value = folders_resp
        folders_resp.__exit__.return_value = False

        with patch("gdrive_manager.get_access_token", return_value="fake_tok"), \
             patch("gdrive_manager.find_or_create_folder", return_value="root_fid"), \
             patch("requests.get", return_value=folders_resp), \
             patch("staging_queue.get_staging_manifest", return_value=idle_manifest), \
             patch("staging_queue.package_and_publish_queue") as mock_pkg:
            flushed = staging_queue.check_and_flush_idle_queues(
                access_token="fake_tok", work_dir="/tmp/merge", only_force_merge=True,
            )
            self.assertEqual(flushed, [])
            mock_pkg.assert_not_called()

    def test_legacy_force_merge_clears_flag_after_three_failures(self):
        manifest = {
            "user": "alice",
            "segments": [
                {"filename": "alice_part1.mp4", "file_id": "f1", "duration": 300.0},
                {"filename": "alice_part2.mp4", "file_id": "f2", "duration": 300.0},
            ],
            "last_live_time": 0,
            "force_merge": True,
            "force_merge_attempts": 2,
            "manifest_file_id": "mfid_1",
        }
        folders_resp = MagicMock(status_code=200)
        folders_resp.json.return_value = {"files": [{"id": "st_alice", "name": "alice"}]}
        folders_resp.__enter__.return_value = folders_resp
        folders_resp.__exit__.return_value = False

        with patch("gdrive_manager.get_access_token", return_value="fake_tok"), \
             patch("gdrive_manager.find_or_create_folder", return_value="root_fid"), \
             patch("requests.get", return_value=folders_resp), \
             patch("staging_queue.get_staging_manifest", return_value=manifest), \
             patch("staging_queue.package_and_publish_queue", return_value={"ok": False, "error": "boom"}), \
             patch("staging_queue.save_staging_manifest", return_value=True) as mock_save:
            flushed = staging_queue.check_and_flush_idle_queues(access_token="fake_tok")

        self.assertEqual(flushed, [])
        self.assertEqual(mock_save.call_count, 2)
        saved = mock_save.call_args_list[-1][0][2]
        self.assertFalse(saved["force_merge"])
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(saved["stage"], "failed")
        self.assertEqual(saved["force_merge_attempts"], 3)
        self.assertEqual(saved["last_error"], "boom")

    def _make_fake_backend(self, existing_rows=None):
        backend = MagicMock()
        backend.is_monitored.return_value = True
        backend.renew_merge.return_value = True
        backend.update_merge.return_value = True
        backend.archive.return_value = "new_drive_fid_123"
        backend.publish.return_value = True
        backend.request.return_value = existing_rows if existing_rows is not None else []
        return backend

    def _fake_download(self, _fid, target_path, access_token=None):
        Path(target_path).write_bytes(b"0" * 300_000)
        return True

    def test_merge_next_happy_path_copy_and_collision_avoidance(self):
        import tempfile
        import record_worker_media

        job = {
            "job_key": "merge:alice",
            "username": "alice",
            "filename": "alice_2026_full.mp4",
            "attempts": 1,
            "payload": {
                "expected_filename": "alice_2026_full.mp4",
                "delete_originals": True,
                "segments": [
                    {
                        "filename": "alice_2026_part1.mp4",
                        "drive_file_id": "fid_one_123456",
                        "size_bytes": 300_000,
                        "recorded_at_iso": "2026-11-20T12:00:00Z",
                    },
                    {
                        "filename": "alice_2026_part2.mp4",
                        "drive_file_id": "fid_two_123456",
                        "size_bytes": 300_000,
                        "recorded_at_iso": "2026-11-20T12:30:00Z",
                    },
                ],
            },
        }
        backend = self._make_fake_backend(existing_rows=[{"filename": "alice_2026_full.mp4"}])
        backend.request.side_effect = lambda method, path, **kw: (
            [job] if path == "rpc/record_worker_claim_job"
            else [{"filename": "alice_2026_full.mp4"}] if path == "tiktok_recordings"
            else []
        )

        def fake_copy(_paths, _durations, output_path):
            Path(output_path).write_bytes(b"1" * 400_000)

        with tempfile.TemporaryDirectory() as tmpdir:
            spool = Path(tmpdir)
            with patch("gdrive_manager.get_access_token", return_value="tok"), \
                 patch("record_worker_media._drive_metadata", return_value={"trashed": False, "capabilities": {"canDownload": True}}), \
                 patch("gdrive_manager.download_file_from_drive", side_effect=self._fake_download), \
                 patch("record_worker_media._probe", return_value=({"codec_name": "h264", "pix_fmt": "yuv420p"}, {"codec_name": "aac"}, 120.0)), \
                 patch("record_worker_media._compatible", return_value=True), \
                 patch("record_worker_media._copy", side_effect=fake_copy) as mock_copy, \
                 patch("record_worker_media._normalize") as mock_norm, \
                 patch("record_worker_media._validate_output", return_value=240.0), \
                 patch("record_worker_media.extract_middle_thumbnail", return_value=None), \
                 patch("gdrive_manager.delete_file_drive") as mock_del_drive, \
                 patch("supabase_sync.delete_recordings_from_supabase", return_value=True) as mock_del_sb, \
                 patch("record_disk.spool_reserve_bytes", return_value=0):
                worked = record_worker_media._merge_next(spool, backend)

            self.assertTrue(worked)
            self.assertEqual(list((spool / "merge").glob("job-*")), [])

        mock_copy.assert_called_once()
        mock_norm.assert_not_called()
        publish_arg = backend.publish.call_args[0][0]
        self.assertEqual(publish_arg["filename"], "alice_2026_merged.mp4")
        self.assertEqual(publish_arg["recorded_at"], "2026-11-20T12:00:00Z")
        self.assertEqual(mock_del_drive.call_count, 2)
        mock_del_sb.assert_called_once_with("alice", ["alice_2026_part1.mp4", "alice_2026_part2.mp4"])
        final_changes = backend.update_merge.call_args_list[-1][0][2]
        self.assertEqual(final_changes["status"], "ready")
        self.assertEqual(final_changes["filename"], "alice_2026_merged.mp4")
        self.assertEqual(final_changes["payload"]["stage"], "done")
        self.assertIsNone(final_changes["lease_owner"])

    def test_merge_next_falls_back_to_normalize_when_incompatible(self):
        import tempfile
        import record_worker_media

        job = {
            "job_key": "merge:alice",
            "username": "alice",
            "filename": "alice_2026_full.mp4",
            "attempts": 1,
            "payload": {
                "segments": [
                    {"filename": "alice_2026_part1.mp4", "drive_file_id": "fid_one_123456", "size_bytes": 300_000},
                    {"filename": "alice_2026_part2.mp4", "drive_file_id": "fid_two_123456", "size_bytes": 300_000},
                ],
            },
        }
        backend = self._make_fake_backend()
        backend.request.side_effect = lambda method, path, **kw: [job] if path == "rpc/record_worker_claim_job" else []

        def fake_norm(_paths, _probes, output_path, upscale=False):
            self.assertFalse(upscale)
            Path(output_path).write_bytes(b"2" * 400_000)

        with tempfile.TemporaryDirectory() as tmpdir:
            spool = Path(tmpdir)
            with patch("gdrive_manager.get_access_token", return_value="tok"), \
                 patch("record_worker_media._drive_metadata", return_value={"trashed": False, "capabilities": {"canDownload": True}}), \
                 patch("gdrive_manager.download_file_from_drive", side_effect=self._fake_download), \
                 patch("record_worker_media._probe", return_value=({"codec_name": "h264", "pix_fmt": "yuv420p"}, {"codec_name": "aac"}, 60.0)), \
                 patch("record_worker_media._compatible", return_value=False), \
                 patch("record_worker_media._copy") as mock_copy, \
                 patch("record_worker_media._normalize", side_effect=fake_norm) as mock_norm, \
                 patch("record_worker_media._validate_output", return_value=120.0), \
                 patch("record_worker_media.extract_middle_thumbnail", return_value=None), \
                 patch("gdrive_manager.delete_file_drive"), \
                 patch("supabase_sync.delete_recordings_from_supabase", return_value=True), \
                 patch("record_disk.spool_reserve_bytes", return_value=0):
                worked = record_worker_media._merge_next(spool, backend)

        self.assertTrue(worked)
        mock_copy.assert_not_called()
        mock_norm.assert_called_once()
        self.assertEqual(backend.update_merge.call_args_list[-1][0][2]["status"], "ready")

    def test_merge_next_marks_permanent_error_failed_without_deleting_originals(self):
        import tempfile
        import requests
        import record_worker_media

        job = {
            "job_key": "merge:alice",
            "username": "alice",
            "filename": "alice_2026_full.mp4",
            "attempts": 1,
            "payload": {
                "segments": [
                    {"filename": "alice_2026_part1.mp4", "drive_file_id": "fid_missing_123", "size_bytes": 300_000},
                    {"filename": "alice_2026_part2.mp4", "drive_file_id": "fid_two_123456", "size_bytes": 300_000},
                ],
            },
        }
        backend = self._make_fake_backend()
        backend.request.side_effect = lambda method, path, **kw: [job] if path == "rpc/record_worker_claim_job" else []

        err_resp = MagicMock(status_code=404)
        http_err = requests.HTTPError("404", response=err_resp)

        with tempfile.TemporaryDirectory() as tmpdir:
            spool = Path(tmpdir)
            with patch("gdrive_manager.get_access_token", return_value="tok"), \
                 patch("record_worker_media._drive_metadata", side_effect=http_err), \
                 patch("gdrive_manager.delete_file_drive") as mock_del_drive, \
                 patch("supabase_sync.delete_recordings_from_supabase") as mock_del_sb, \
                 patch("record_disk.spool_reserve_bytes", return_value=0):
                worked = record_worker_media._merge_next(spool, backend)

            self.assertTrue(worked)
            self.assertEqual(list((spool / "merge").glob("job-*")), [])

        mock_del_drive.assert_not_called()
        mock_del_sb.assert_not_called()
        final_changes = backend.update_merge.call_args_list[-1][0][2]
        self.assertEqual(final_changes["status"], "failed")
        self.assertEqual(final_changes["payload"]["stage"], "failed")
        self.assertIn("alice_2026_part1.mp4", final_changes["last_error"])

    def test_merge_next_retries_transient_error_then_fails_at_max_attempts(self):
        import tempfile
        import record_worker_media

        for attempts, expected_status in ((1, "queued"), (record_worker_media.MERGE_MAX_ATTEMPTS, "failed")):
            job = {
                "job_key": "merge:alice",
                "username": "alice",
                "filename": "alice_2026_full.mp4",
                "attempts": attempts,
                "payload": {
                    "segments": [
                        {"filename": "alice_2026_part1.mp4", "drive_file_id": "fid_one_123456", "size_bytes": 300_000},
                        {"filename": "alice_2026_part2.mp4", "drive_file_id": "fid_two_123456", "size_bytes": 300_000},
                    ],
                },
            }
            backend = self._make_fake_backend()
            backend.request.side_effect = lambda method, path, j=job, **kw: [j] if path == "rpc/record_worker_claim_job" else []

            with tempfile.TemporaryDirectory() as tmpdir:
                spool = Path(tmpdir)
                with patch("gdrive_manager.get_access_token", return_value="tok"), \
                     patch("record_worker_media._drive_metadata", side_effect=RuntimeError("network blip")), \
                     patch("record_disk.spool_reserve_bytes", return_value=0):
                    record_worker_media._merge_next(spool, backend)

            final_changes = backend.update_merge.call_args_list[-1][0][2]
            self.assertEqual(final_changes["status"], expected_status)
            self.assertIn("network blip", final_changes["last_error"])

    def test_sync_recording_strips_duration_seconds_on_missing_column_400(self):
        bad_res = MagicMock(
            status_code=400,
            text='{"code":"PGRST204","message":"Could not find the \'duration_seconds\' column of \'tiktok_recordings\'"}',
        )
        ok_res = MagicMock(status_code=201, text="[]")

        prev_flag = supabase_sync._HAS_DURATION_COLUMN
        supabase_sync._HAS_DURATION_COLUMN = True
        try:
            with patch.object(supabase_sync, "SUPABASE_KEY", "test-key"), \
                 patch("requests.post", side_effect=[bad_res, ok_res]) as mock_post:
                ok = supabase_sync.sync_recording_to_supabase(
                    user="alice",
                    filename="alice_2026-12-26_12-00-00_full.mp4",
                    size_bytes=500_000,
                    drive_file_id="fid_1234567890",
                    duration_seconds=1200.0,
                    source="staging_queue",
                )
            self.assertTrue(ok)
            self.assertEqual(mock_post.call_count, 2)
            self.assertIn("duration_seconds", mock_post.call_args_list[0].kwargs["json"][0])
            self.assertNotIn("duration_seconds", mock_post.call_args_list[1].kwargs["json"][0])
            self.assertFalse(supabase_sync._HAS_DURATION_COLUMN)
        finally:
            supabase_sync._HAS_DURATION_COLUMN = prev_flag

    def test_download_file_from_drive_fast_fails_on_404_and_retries_transient(self):
        import tempfile
        import requests
        import gdrive_manager

        with tempfile.TemporaryDirectory() as tmpdir:
            dest = str(Path(tmpdir) / "seg.mp4")

            res_404 = MagicMock(status_code=404)
            res_404.__enter__.return_value = res_404
            res_404.__exit__.return_value = False
            with patch("requests.get", return_value=res_404) as mock_get:
                self.assertFalse(gdrive_manager.download_file_from_drive("fid_missing", dest, access_token="tok"))
                self.assertEqual(mock_get.call_count, 1)

            res_ok = MagicMock(status_code=200)
            res_ok.iter_content.return_value = [b"x" * 1024]
            res_ok.__enter__.return_value = res_ok
            res_ok.__exit__.return_value = False
            with patch("requests.get", side_effect=[requests.ConnectionError("reset"), res_ok]) as mock_get, \
                 patch("time.sleep"):
                self.assertTrue(gdrive_manager.download_file_from_drive("fid_ok", dest, access_token="tok"))
                self.assertEqual(mock_get.call_count, 2)
                self.assertEqual(Path(dest).stat().st_size, 1024)


if __name__ == "__main__":
    unittest.main()
