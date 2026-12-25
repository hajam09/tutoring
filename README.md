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
`DEBUG=True`, verification emails are printed to the development server console.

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
