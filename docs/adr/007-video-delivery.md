# ADR 007 — Video delivery at scale

Status: **proposed 2026-10-04, design only, nothing built.** Needs owner answers (end of this page) and an AWS account before any code. Code it would replace: `app/modules/courses/admin.py` (upload), `app/api/files.py` (signed playback), `app/platform/storage/local.py`.

## Context

A lecture video is uploaded by staff as the raw request body to the API (`LECTURE_VIDEO_MAX_BYTES`, 200 MB), written to a local disk volume shared by the API and worker, and played through a signed, expiring `/api/v1/files/{token}` link that the API itself serves. That is fine for a demo and wrong for launch:

- **One disk.** A second API instance, or a replaced container, does not see the file. Local storage cannot be the production store.
- **The API carries the bytes.** Every upload and every minute watched passes through a Python process that should be answering requests. A few dozen students streaming would use all of an instance's connections.
- **One quality, and nothing checks the file.** A single MP4 stalls on a phone with a weak connection. The upload stores whatever bytes it was sent under a `.mp4` name: it is not checked to be a video, or that its index is at the front (which decides how fast it starts).
- **Uploading 200 MB in one request** fails on a flaky connection and loses everything; there is no progress or resume.
- **Anyone with a link has the video** until it expires (playback links last one hour by default, `LECTURE_PLAYBACK_URL_TTL_SECONDS`; a downloaded copy has no limit at all).

## Decision (proposed)

Four independent pieces, buildable in this order. Each is useful alone.

1. **S3 as the store (replaces local disk).** A `StorageBackend` interface already exists in practice (`put`, `get`, `delete`, `path_for`); add an S3 implementation behind the same calls and choose by setting. Question images and PDFs move with it. Private bucket, encryption on, no public access.
2. **Direct, resumable upload.** Staff ask the API for an upload (`POST /admin/lectures/{id}/video-uploads`), the API returns S3 multipart presigned part URLs (each part about 8 MB, 10-minute expiry, a size cap fixed in the policy), the browser uploads parts in parallel with a progress bar and retries a failed part, then calls `…/complete`. The API verifies the object exists, its size and type (`ftyp` box), and records the `VideoAsset`. The API never sees the bytes. Abandoned uploads are removed by an S3 lifecycle rule (incomplete multipart uploads after 1 day).
3. **HLS ladder.** After `complete`, a job (AWS Elemental MediaConvert, a managed transcoder, rather than ffmpeg in our workers) makes HLS with three renditions (for example 240p, 480p, 720p; the exact ladder is a cost decision) and a poster. An outbox event `courses.video_uploaded` starts it and an EventBridge or SNS callback sets `VideoAsset.status = ready`. Until then a lecture cannot be published (`lecture_needs_video` already exists and would also cover "not ready").
4. **CDN with signed access.** CloudFront in front of the bucket, origin access control (the bucket is never public), **signed cookies or signed URLs** issued by `GET /lectures/{id}` after the existing entitlement check, valid for the length of the lecture plus a margin. The API stops serving video bytes; `/files/{token}` stays only for small images and PDFs.

What stays the same: entitlement rules, who may watch (`courses/service.py`), lecture progress, notes, the lecture and course tables. `VideoAsset` already has a `status`; it gains the values `uploading`, `processing` and `failed` (today only `ready` is used), and `hls_manifest_key` and `renditions`.

## Consequences

- API load becomes independent of how many students watch. Cost moves to S3 storage, MediaConvert minutes (paid once per upload), and CloudFront transfer (paid per minute watched), which grows with success.
- Signed URLs do not stop a determined student from screen-recording or sharing a short-lived link. DRM (Widevine and FairPlay) would, at real cost and complexity; it is **not** proposed for launch.
- Existing local videos need a one-off migration job: upload each to S3, transcode, switch the asset, delete the local file. Until each is done it keeps playing from the old path (the lecture response says which kind it is).
- Staging must mirror this (bucket, MediaConvert role, CloudFront key pair), so it is blocked on the AWS environment item in `docs/LAUNCH_CHECKLIST.md`.

## Rejected

- **ffmpeg in our Celery workers.** Cheap to start, but video transcoding is CPU-heavy and spiky, would starve the AI and email queues unless given its own fleet, and needs us to operate it. Revisit only if MediaConvert's price per minute is too high for the catalogue size.
- **A video platform (Vimeo, Mux, YouTube unlisted).** Fastest to launch and gives adaptive streaming, but per-viewer or per-minute pricing at student scale, a third party holding the course content, and weaker control over who can watch. A reasonable fallback if the build above is too slow for launch.
- **Keeping one MP4 on S3 behind CloudFront.** Fixes the disk and API load, not the weak-connection experience. A valid first step if HLS must wait.

## Open questions for the owner

1. **How many hours of video at launch, and how many new hours a month?** This sizes storage and transcoding cost and decides whether a hosted platform is cheaper than the build.
2. **Is stopping casual sharing enough,** or is DRM needed (content licensed from teachers who require it)?
3. **Will students download lectures to watch offline?** That needs a different, far more restricted design.
4. **Launch with one MP4 on S3 and CloudFront (steps 1, 2 and 4) and add HLS later?** It is about a third of the work and removes the two real launch risks.

## Tests that would be required

Multipart completion with a missing, reordered or oversized part; a completed object that is not a video; an upload completed twice; publishing a lecture whose video is processing or failed; signed access refused after the entitlement ends, for another lecture's path, and after expiry; the migration job run twice; abandoned uploads cleaned up.
