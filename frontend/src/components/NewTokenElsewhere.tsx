// A new API token whose answer came after the user left the API tokens page (lib/newToken.ts):
// its value, once, in a dialog over the page they're on. The dialog is the Tokens page's own
// (already loaded: the token was made there), so the first load carries none of it.

import { lazy, Suspense } from "react";
import { forgetNewTokenElsewhere, useNewTokenElsewhere } from "../lib/newToken";

const NewTokenDialog = lazy(() => import("../pages/admin/Tokens").then((page) => ({ default: page.NewTokenDialog })));

export function NewTokenElsewhere() {
  const created = useNewTokenElsewhere();
  if (!created) return null;
  return (
    <Suspense fallback={null}>
      <NewTokenDialog created={created} onDone={forgetNewTokenElsewhere} />
    </Suspense>
  );
}
