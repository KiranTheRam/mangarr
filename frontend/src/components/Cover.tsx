import { useState, type ReactNode } from "react";

/** A cover from a metadata provider. Providers replace covers and drop the old
 * address, so show the fallback rather than the browser's broken image. */
export function Cover({
  src,
  alt = "",
  className,
  lazy = false,
  fallback = null,
}: {
  src: string;
  alt?: string;
  className?: string;
  lazy?: boolean;
  fallback?: ReactNode;
}) {
  const [failed, setFailed] = useState("");
  if (!src || failed === src) return <>{fallback}</>;
  return (
    <img
      src={src}
      alt={alt}
      className={className}
      loading={lazy ? "lazy" : undefined}
      onError={() => setFailed(src)}
    />
  );
}
