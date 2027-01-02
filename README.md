# Tutoring

## Local setup

1. Create and activate a virtual environment:

   ```powershell
   python -m venv .venv
   .venv\Scripts\Activate.ps1
   ```

2. Install dependencies:

   ```powershell
   python -m pip install -r requirements.txt
   ```

3. Copy `.env.example` to `.env` and set a private `SECRET_KEY`.

4. Start the development server:

   ```powershell
   python manage.py runserver
   ```

The project uses SQLite by default. Set `DATABASE_URL` to configure another
database. Run `python manage.py migrate` to create the database tables. With
`DEBUG=True`, outgoing email is printed by Django's console backend; verification
and child setup links, recipient addresses and message contents will therefore
be visible in the local terminal. Do not use debug mode in production.
When `DEBUG=True`, Django Debug Toolbar is available at
`http://localhost:8000/__debug__/`.

With `DEBUG=False`, Django uses its SMTP backend. Configure `EMAIL_HOST`,
`EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS` (or
`EMAIL_USE_SSL`), and `DEFAULT_FROM_EMAIL` in the deployment environment for
your mail provider. Keep credentials out of source control.

## Local demo data

With `DEBUG=True`, create repeatable, Faker-generated tutor, student and parent
accounts with `python manage.py bake`. It creates 20 accounts by default (5
tutors, 10 students and 5 parents). Use `--users 20` to choose a total split
or set exact role counts with `--tutors 5 --students 12 --parents 3`.
Use `--seed 7` for a repeatable dataset. Set role and per-owner record targets
independently; supported targets include education, qualifications, subject
offers, availability, features, badges, favourites, parent links, completed
lessons, lesson requests, reschedules, conversations, messages, questions,
reviews, comments, reactions, reports and notifications. Set shared reference
data totals with `--subjects`, `--teaching-features` and `--badge-types`.
For example:

```powershell
python manage.py bake --tutors 20 --students 200 --parents 40 `
  --education-per-tutor 3 --qualifications-per-tutor 4 `
  --subject-offers-per-tutor 5 --availability-slots-per-tutor 8 `
  --favourites-per-student 3 --lesson-requests-per-tutor 2 `
  --batch-size 2000 --seed 7
```

Use `python manage.py bake --help` for every available count option. The
`--minor-student-ratio` option controls the share of students aged 13–17;
generated students are never younger than 13. Generated accounts use
`Tutoring-demo-123!` by default; override it with `--password`. The command
uses batched inserts, does not delete existing accounts, and can be rerun with
the same seed to top up per-owner record targets.

The Terms and Privacy pages currently contain marked placeholders, not final
legal wording. Increment `TERMS_VERSION` or `PRIVACY_NOTICE_VERSION` when the
corresponding approved notice changes; signed-in users must then accept it
before continuing.

Profile pictures are stored under `PRIVATE_MEDIA_ROOT` and served through
permission-checked URLs. After deploying this change, run
`python manage.py move_profile_pictures` once to safely move existing pictures
out of `MEDIA_ROOT`. Do not configure a web server to serve the old
`profile_pictures/` directory as public media.

Contact enquiries are stored for staff follow-up and emailed to active staff
accounts. The public form allows five submissions per IP address per hour.
Staff can review and mark enquiries handled in the Django admin.

## Stripe Checkout local testing

Checkout is restricted to Stripe test-mode keys. Set `STRIPE_SECRET_KEY` to a
test secret key in `.env`; live and non-test keys prevent Django from starting.
Run the app locally, then in another terminal run:

```powershell
stripe login
stripe listen --forward-to localhost:8000/payments/webhook/stripe/
```

Copy the `whsec_...` value printed by `stripe listen` into
`STRIPE_WEBHOOK_SECRET` in `.env`, then restart Django. Use Stripe test mode
only; never put live keys or card details in the repository.

## Lesson reminder schedule

Run `venv\Scripts\python.exe manage.py send_lesson_reminders` every 15
minutes using Task Scheduler or another scheduler. Each run selects confirmed
lessons starting 23 hours 45 minutes to 24 hours later; a unique event key
prevents duplicate reminders if the command is retried.

Tutor questions are private until answered; answered questions are public
unless hidden by permitted staff. Questions are included in the asker’s export,
and deletion anonymizes and hides the asker’s question. A tutor’s own answer is
included in that tutor’s export; deleting the tutor hides the question and
removes the answer. Comments and reactions are included in the author’s export.
Deletion removes the user’s reactions and comments, keeping a text-free
placeholder when a deleted comment has replies.

Private messages are text-only and limited to 20 per account per hour. Message
text is included in participant exports; on account deletion, messages authored
by that account are cleared and detached while the thread and report-access
audit remain for the other participant. Staff can open a conversation only
from a report, and each access is recorded.

## Proposed data-retention choices — please confirm

- On approved deletion, deactivate the account, replace its identifying fields,
  clear a student's date of birth, rotate public/link identifiers, and delete
  profile pictures, tutor qualification files and badge evidence.
- Keep lesson and append-only payment history because lessons and amounts are
  needed to preserve booking and payment records. The retention duration still
  needs confirmation.
- Keep reports and moderation, badge-review, and deletion audit records for
  staff review. Detach the reporter/account references where possible; report
  details remain restricted to permitted staff. The retention duration still
  needs confirmation.
- Keep legal acceptance versions/timestamps and under-13 consent history, but
  detach account and accepting-person references after approved deletion.
- Keep a minimal export/deletion audit record, including whether safeguarding
  data was excluded and flagged for staff review, without retaining a link to
  the anonymised account. Downloaded export archives are not retained by the
  application.
- Keep reported-message threads and staff conversation-access records for
  moderation and safeguarding review; remove the deleted account’s message
  text and sender link while preserving the other participant’s messages.
- Keep contact enquiries for staff follow-up until a retention period is
  confirmed. They are included in a user's export when the enquiry email
  matches their account email and are deleted with that account.

## Permissions

`LoginRequiredMiddleware` protects new views by default. Mark intentional public
views with Django's `@login_not_required`. For authenticated views, use
`@role_required(User.Role.TUTOR)` or `RoleRequiredMixin`; add
`VerifiedEmailRequiredMixin` when verification is required. Object detail views
should use `OwnershipRequiredMixin` and an `owner_field` pointing to the user
relation, so users only fetch their own objects.

Every view or service that books, pays, posts or messages must also enforce
`@interaction_required` or `InteractionRequiredMixin` for views, and call
`can_interact(student)` for service operations. This applies when a parent or
admin acts on a student's behalf as well as when the student acts directly.
The check requires verified email for everyone and an approved link to an
active, verified parent for students under 18.
