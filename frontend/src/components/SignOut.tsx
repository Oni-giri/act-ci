import { useSession } from "../lib/data";
import { useSignOut } from "../lib/signOut";

/**
 * Sign out: only when password login is on (a login proxy signs out on its own). A real form
 * POST to /logout with a CSRF token fresh from the server, so the server keeps its own rules.
 */
export function SignOutButton() {
  const session = useSession();
  const signOut = useSignOut();
  if (!session.data?.password_login) return null;
  return (
    <form method="post" action="/logout" onSubmit={(event) => void signOut.onSubmit(event)} className="act-signout" noValidate>
      <input type="hidden" name="csrf_token" value={signOut.csrfToken ?? ""} />
      <button
        type="submit"
        className="om-btn om-btn-g act-signout-btn"
        disabled={!signOut.csrfToken}
        aria-busy={signOut.pending || undefined}
      >
        Sign out
      </button>
    </form>
  );
}
