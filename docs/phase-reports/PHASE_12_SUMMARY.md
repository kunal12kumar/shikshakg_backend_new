# Phase 12 summary — push notifications for exam dates

Branch `phase/12-push-notifications` (from `phase/11-exam-events`) · 2026-10-02 · you asked for push notifications (decision record `docs/adr/003-push-notifications.md`). Technical detail in [`PHASE_12_REPORT.md`](PHASE_12_REPORT.md).

**Important:** I have checked that the backend can sign in to your real Firebase project and that Firebase accepts our requests (it correctly refused a fake device). **A real notification has now been delivered** to a Chrome browser through our sender (the open test page received it). The whole chain has also been proven: publishing an exam date led to a notification reaching the browser about 46 seconds later through the real queue and worker. You confirmed the Windows pop-up appeared. Not yet proven: phones and other browsers.

The Firebase key you pasted in chat should be replaced: it is in the chat history. It is stored outside the repository and read from a file path (`FCM_SERVICE_ACCOUNT_FILE`); to rotate it, replace the file.

## What a student gets now

- **Nothing is sent unless they turn it on.** They opt in to "exam dates" (`PUT /notifications/preferences/exam_events`). Until then, no notifications.
- **Their phone or browser registers itself** (`POST /notifications/devices`) and can remove itself at sign-out. A student can have up to 10 devices; the least recently used are dropped beyond that. If a phone is shared, the next person to sign in takes over its registration.
- **What they get, for exams they follow:**
  - A message when staff publish a new date, or correct one ("New date: SSC CGL", "Date changed: SSC CGL", "Cancelled: SSC CGL").
  - A reminder **7 days** and **1 day** before an application deadline, admit card date or exam date, sent in the morning (08:00 IST).
- **In Hindi or English**, whichever they chose. The Hindi wording is mine and has not been read by a Hindi speaker.
- **Kind limits:** at most 3 a day (placeholder), none between 9 p.m. and 7 a.m. in their own time zone (a message that arrives at night waits until morning instead of being lost), and no personal information on the lock screen: only the exam name, the event title and the date.

## What happens behind the scenes

- When a date is published, the system queues one message per eligible student: follows that exam, opted in, has a device, active account. Queuing twice (a repeated event, the reminder job running again) never produces two messages.
- A sender runs every minute. It re-checks everything just before sending (the event is still published, they are still opted in, they still have a device, the daily limit, quiet hours), because things change between queuing and sending.
- If Firebase is having trouble, the message is retried later with growing waits, and given up after 5 tries. If a phone's token is no longer valid, that phone is switched off and not tried again.
- Several workers can run at once without sending anything twice, and a worker that dies mid-send does not strand the message.
- A switch (`PUSH_ENABLED=false`) pauses all sending; messages just wait.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | Sending a message and recording it can't happen atomically; a crash between them could send twice. | The result is saved right after each student's send, and a worker takes a short "lease" on a message, so a crash resends at most the one in flight. |
| 2 | Messages due at night would be lost if simply skipped. | Quiet hours postpone the message until they end, without counting as a failure. The daily limit still drops extras by design. |
| 3 | Two workers could grab the same message. | Rows are claimed with a database lock that skips rows others hold. I removed it (and the lease) to prove the tests fail without them. |
| 4 | A reminder queued for a date that was later moved would say "in 7 days" wrongly. | The date is re-checked at send time and the reminder is dropped if the date moved. |
| 5 | The number of newly queued messages came back as -1 from the database. | Count the returned rows instead. |
| 6 | The Phase 10 sketch checker failed again because the sketched tables were now real. | Removed them from the sketch file. |

## Not finished or not verified

- **Only part of the chain is proven live:** our sender to Firebase to a Chrome page. The queue and worker have been tested only with a pretend sender.
- **You still haven't said whether there is a mobile app or only the website.** I built it to accept Android, iOS and web tokens through Firebase; the app or site must still request the user's permission and give us the token. Web push may need extra setup on the website side.
- **Only exam dates are covered.** Revision reminders, study-plan nudges and current affairs are not wired, and there are no marketing messages.
- **Consent:** an explicit opt-in per category, off by default. I have not checked this against Indian law.
- No cleanup of old delivery records or long-unused devices yet, and no screen for staff to see failures.
- The limits (3 a day, 9 p.m. to 7 a.m., 5 tries) are my placeholders.

## Decisions I need from you

1. Is there a mobile app, or only the website? (Decides what the frontend must do and whether web push needs more work.)
2. A real device token to run one real test: needs a small web test page (I can build it) or your app.
3. Which pushes next: revision reminders, study-plan, current affairs? Are marketing messages wanted at all?
4. Who reviews the Hindi wording?
