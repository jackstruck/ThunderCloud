# Telegram archived videos still needing review

As of 2026-11-27, these 13 originals remain in `needs_review`. Each pinned CSEK archive generation was downloaded and verified against its SQL byte count and SHA-256 receipt. A read-only FFmpeg probe decoded a frame at the listed good point and failed to produce a frame at the listed later point. The probe is a sample, not a complete map of every damaged interval or proof that all earlier frames decode. The importer must not accept a shorter video as a complete copy without an explicit decision about missing content.

| Message ID | Reported video duration | Latest sampled frame that decoded | First later sample that failed |
| --- | ---: | ---: | ---: |
| 1836 | 290.3 s | 145.1 s | 217.7 s |
| 2008 | 302.5 s | 75.6 s | 151.3 s |
| 2029 | 322.9 s | 161.4 s | 242.1 s |
| 2036 | 238.8 s | 59.7 s | 119.4 s |
| 2038 | 251.6 s | 62.9 s | 125.8 s |
| 2383 | 47.7 s | 23.8 s | 35.8 s |
| 2620 | 118.5 s | 59.3 s | 88.9 s |
| 2797 | 76.0 s | 19.0 s | 38.0 s |
| 2814 | 57.0 s | 28.5 s | 42.8 s |
| 2909 | 59.5 s | 14.9 s | 29.7 s |
| 2910 | 61.5 s | 15.4 s | 30.8 s |
| 4087 | 63.9 s | 31.9 s | 47.9 s |
| 4089 | 468.5 s | 351.4 s | 421.6 s |

Messages 4814 and 6263 were removed from review after a full-frame-count recovery using converter v2; their original archives remain unchanged. The read-only diagnostic command is [`scripts/review_telegram_media.py`](../scripts/review_telegram_media.py). It processes one archive at a time in a temporary directory and removes the local download afterward. The production importer still requires complete, validated video coverage for all 13 rows above.
