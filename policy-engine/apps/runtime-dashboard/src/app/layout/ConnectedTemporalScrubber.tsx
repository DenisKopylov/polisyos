import { useLayoutEffect } from "react";

import { useTemporalRange } from "@/api/hooks/useTemporalRange";
import { TemporalScrubber, useMaybeTemporalCursor } from "@/shared/ui/temporal";

type ConnectedTemporalScrubberProps = {
  className?: string;
  runId: string | null;
};

export function ConnectedTemporalScrubber({
  className,
  runId,
}: ConnectedTemporalScrubberProps) {
  const cursor = useMaybeTemporalCursor();
  if (!cursor) {
    return null;
  }
  return (
    <ConnectedTemporalScrubberInner
      className={className}
      cursor={cursor}
      runId={runId}
    />
  );
}

function ConnectedTemporalScrubberInner({
  className,
  cursor,
  runId,
}: ConnectedTemporalScrubberProps & {
  cursor: NonNullable<ReturnType<typeof useMaybeTemporalCursor>>;
}) {
  const query = useTemporalRange(runId, Boolean(runId));
  const capabilities =
    runId &&
    query.isSuccess &&
    !query.isFetching &&
    !query.isPaused &&
    query.data.runId === runId
      ? query.data
      : null;
  const { setTemporalCapabilities } = cursor;
  const pathname = globalThis.location?.pathname;

  useLayoutEffect(() => {
    setTemporalCapabilities(capabilities);
  }, [capabilities, pathname, runId, setTemporalCapabilities]);

  return capabilities && cursor.capabilities === capabilities ? (
    <TemporalScrubber className={className} />
  ) : null;
}
