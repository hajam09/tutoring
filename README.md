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
