# Privacy and data retention

A description of what the software does, for whoever writes the privacy policy. It isn't legal advice, and Tripzy claims no certification or compliance with any law.

| Data | Why | Kept |
|---|---|---|
| Name, email, chosen avatar | Account; shown to fellow trip members | Until removed by hand (no self-service deletion yet) |
| Password | Sign-in | Only an Argon2id hash |
| Sessions: hashed refresh token | Staying signed in, ending sessions | Until 7 days after they expire (needs the daily cleanup job) |
| Verification and reset tokens (hashed) | One-time links | Same |
| Trips, expenses, splits, payments | The product | Indefinitely. Deleting hides them and keeps the rows |
| Trip activity (who changed what) | Audit trail shared by members | Indefinitely; append-only |
| Invitations, including the email addresses of people who never joined | Inviting | Indefinitely |
| Notifications | In-app inbox | 180 days (`NOTIFICATION_RETENTION_DAYS`) |
| Server logs: path, status, duration, IP address (from rate-limit and proxy logs), request id | Operating the service | Decided by the host |

**Who sees what.** Only active members see a trip, including each other's names and emails. A removed member loses access at once; their past expenses stay, because other people's balances depend on them. Account events are visible only to their owner. Payment references are visible to the trip's members.

**Third parties.** The database host (Neon), the SMTP provider and the web host. There is no analytics, advertising or tracking. Tripzy stores no bank or card details and moves no money.

**Cookies and browser storage.** One HttpOnly sign-in cookie, plus a `tripzy.session` flag in local storage that holds no token.

**Before launch, decide:** a privacy policy and contact, how long to keep data, and how someone asks for a copy or for erasure. Erasure can't be a plain delete: shared expenses refer to the person. The safe approach is to anonymise the account (name, email, avatar, password hash, sessions) and keep the amounts. That isn't built.
