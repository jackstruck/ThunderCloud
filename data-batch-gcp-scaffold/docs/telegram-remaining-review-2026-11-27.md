# Telegram archived video recovery, 2026-11-27

**Resolved at 14:36 UTC:** The operator approved recovering useful portions of damaged videos and skipping any that could not be safely recovered. All 13 originals below yielded a contiguous, decodable video prefix. The one-time [`salvage_telegram_review.py`](../scripts/salvage_telegram_review.py) command verified each pinned original against its archive receipt, decoded with FFmpeg stopping at the first damaged packet, encoded the preceding frames, and required the output to decode fully with the same frame count. It created one version 3 output per original with `start_ms=0`, `end_ms` set to the recovered duration, and item `last_error_code=partial_video_salvage`. The 13 original archive generations remain unchanged. All 13 output copies were uploaded and queued; a targeted SQL and encrypted GCS metadata audit found 0 problems. None had to be skipped.

These are **partial copies**. Their presence in the queue does not mean the remainder of the original video was recovered. The ordinary converter still requires complete coverage and does not silently accept truncated media.

Before recovery, these 13 originals were in `needs_review`. Each pinned CSEK archive generation was downloaded and verified against its SQL byte count and SHA-256 receipt. A read-only FFmpeg probe decoded a frame at the listed good point and failed to produce a frame at the listed later point. The probe was a sample, so the verified recovered prefix can end earlier than the last good random-access sample.

| Message ID | Reported video duration | Verified recovered prefix | Decoded frames |
| --- | ---: | ---: | ---: |
| 1836 | 290.3 s | 111.845 s | 3,352 |
| 2008 | 302.5 s | 144.100 s | 4,323 |
| 2029 | 322.9 s | 156.281 s | 3,747 |
| 2036 | 238.8 s | 79.313 s | 2,377 |
| 2038 | 251.6 s | 123.075 s | 3,680 |
| 2383 | 47.7 s | 24.333 s | 730 |
| 2620 | 118.5 s | 70.080 s | 3,504 |
| 2797 | 76.0 s | 37.433 s | 1,123 |
| 2814 | 57.0 s | 36.600 s | 1,098 |
| 2909 | 59.5 s | 22.397 s | 537 |
| 2910 | 61.5 s | 15.833 s | 380 |
| 4087 | 63.9 s | 32.741 s | 785 |
| 4089 | 468.5 s | 213.958 s | 5,135 |

Messages 4814 and 6263 were removed from review after a full-frame-count recovery using converter v2; their original archives remain unchanged. The read-only diagnostic command is [`scripts/review_telegram_media.py`](../scripts/review_telegram_media.py). It processes one archive at a time in a temporary directory and removes the local download afterward.
