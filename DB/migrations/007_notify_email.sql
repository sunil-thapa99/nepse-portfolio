-- Optional email for IPO-applied notifications (SendGrid). Null = no email.
ALTER TABLE meroshare_credentials ADD COLUMN IF NOT EXISTS notify_email text;
