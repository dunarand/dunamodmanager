# Optional GitHub Token Setup

DMM can look up public GitHub mod releases and check for updates without a Personal Access Token
(PAT). Add one if you frequently hit GitHub's REST API rate limit: the usual quota increases from 60
requests/hour per IP address to 5,000 requests/hour per user. The authenticated quota is shared
across all your PATs and other apps making requests on your behalf; creating more tokens does not
give DMM a separate allowance. See
[GitHub's rate limit documentation](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api).

DMM revalidates cached mod metadata with conditional requests. When an authenticated request returns
`304 Not Modified`, it does not consume GitHub's primary quota. Unauthenticated conditional requests
still count. See
[GitHub's caching guidance](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api#use-conditional-requests).
The token applies to GitHub mod release lookups; DMM's application update checker uses a separate
request path.

## Create and configure a token

1. Open **Preferences** (`Ctrl+,`) → **General** → **GitHub API** and click **Create Token**.
   Alternatively, sign in to GitHub and open the
   [fine-grained token creation page](https://github.com/settings/personal-access-tokens/new).
2. Give the token a recognizable name, such as `DMM`, and choose an expiration date.
3. Keep your own account as **Resource owner**. Under **Repository access**, select
   **Public Repositories (read-only)**. Do not select all repositories or private repositories.
4. Leave **Permissions** without any added permissions. Public repository reads are included; DMM's
   public release lookups need no extra repository or account permissions, write access, or classic
   token scopes. See
   [GitHub's token creation guide](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens).
5. Click **Generate token**, copy it, and paste it into DMM's **Personal Access Token** field. DMM
   saves the field automatically. Keep your desktop keyring available and unlocked.

## Storage and privacy

In normal desktop use, DMM stores the token locally in your OS keyring, rather than in plaintext
configuration files. DMM sends it to GitHub to authenticate API requests; it is not uploaded to DMM
servers or other external storage. Authorization headers and token fields are redacted from DMM's
logs. Treat the token like a password and never paste it into bug reports or screenshots.

Developer exception: container/headless development can enable a plaintext credential fallback
through `DMM_DEV_CONTAINER` or `DMM_DEV_PLAINTEXT_KEYRING`. Keep this mode disabled for normal use.

## Replace or remove a token

When a token expires or is revoked, generate a replacement with the same minimal access and replace
the value in **Preferences** → **General** → **GitHub API**. Clear the field to remove the saved
token from DMM. To invalidate it everywhere, also delete it from
[GitHub's fine-grained token settings](https://github.com/settings/personal-access-tokens).
Without a token, public release lookups return to the unauthenticated quota. If the quota is
exhausted, wait for it to reset before retrying.
