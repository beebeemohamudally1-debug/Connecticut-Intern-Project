# Email setup

The website sends codes, password notices, registration decisions and subscription messages by email.
The values go in a file called `.env`, next to `manage.py`. Git ignores that file, so it never goes to GitHub.

**Never paste a password or key in a chat, a commit, a screenshot or `.env.example`.**

| | Gmail | Resend |
|---|---|---|
| Good for | Testing and a small number of emails | The live website |
| You need | A Gmail account with 2-Step Verification | A domain you own |
| Sends to | Anyone | Anyone once the domain is verified. Before that, only your own Resend address |

If both are filled in, Gmail is used. If both are empty, emails are printed in the terminal.

## Option 1: Gmail

1. Sign in to the Gmail account that will send the emails.
2. Open https://myaccount.google.com/security and turn on **2-Step Verification**.
3. Open https://myaccount.google.com/apppasswords, type a name such as `HandyConnect` and create the password.
   Google shows 16 letters, once.
4. Copy `.env.example` to `.env` and fill in:

   ```
   GMAIL_ADDRESS=your.address@gmail.com
   GMAIL_APP_PASSWORD=the 16 letters
   ```

If the app passwords page says it is not available, 2-Step Verification is off, or a school or work account blocks it.
Use a personal Gmail account.

## Option 2: Resend

1. Create an account on https://resend.com.
2. Open **Domains**, add your domain, and copy the DNS records it shows to the company where you bought the domain.
   Wait until Resend says **Verified**.
3. Open **API Keys** and create a key that may only send.
4. In `.env`, leave the two Gmail lines empty and fill in:

   ```
   RESEND_API_KEY=your key
   DEFAULT_FROM_EMAIL=HandyConnect <no-reply@yourdomain.mu>
   ```

## Check it

Restart the website after changing `.env`. Then run:

```
python manage.py check_email
python manage.py check_email --to your.own@address.com
```

The first command shows which service is used and anything that looks wrong. The second sends one test email.
Look in the spam folder too. When it fails, the command says what to do.

| Message | Meaning |
|---|---|
| Gmail refused the sign-in | It is not an app password, or it was removed. Create a new one |
| The mail server did not answer | Port 587 is blocked. Try another network, or ask the host |
| The sender address was refused | With Resend, the domain in `DEFAULT_FROM_EMAIL` is not verified |
| The address in --to was refused | A spelling mistake, or Resend without a verified domain |

## On the server

Put the same values on the server, in one of two places:

- in a `.env` file next to `manage.py`, readable only by the account that runs the website (`chmod 600 .env` on Linux), or
- in the host's own page for environment variables or secrets. These win over `.env`.

Run `python manage.py check_email --to ...` **on the server** too. Some hosts block port 587 on free plans.

## When an email cannot be sent

- Someone who waits for a code is told that the email could not be sent, and can try again at once.
- An approval, a rejection, a changed password and an invoice are kept. The problem is written in the server's log.
