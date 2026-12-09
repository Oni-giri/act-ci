import { isRouteErrorResponse, useRouteError } from "react-router";
import { isChunkLoadError, reloadOnceForMissingChunk } from "../lib/build";
import { AppLink } from "../lib/links";

function sessionStore(): Storage | null {
  try {
    return window.sessionStorage;
  } catch {
    return null;
  }
}

export function RouteError() {
  const error = useRouteError();
  // A missing code file usually means Act-CI was upgraded while this tab was open.
  if (isChunkLoadError(error) && reloadOnceForMissingChunk(sessionStore(), () => window.location.reload())) {
    return null;
  }
  const message = isRouteErrorResponse(error)
    ? `${error.status} ${error.statusText}`
    : isChunkLoadError(error)
      ? "Part of the app couldn't be loaded. Act-CI may have been updated: reload the page."
      : "Something went wrong while showing this page.";
  return (
    <div className="om-page-col" role="alert">
      <h1>Something went wrong</h1>
      <p>{message}</p>
      <p>
        <AppLink href="/">Go to the start page</AppLink>
      </p>
    </div>
  );
}
