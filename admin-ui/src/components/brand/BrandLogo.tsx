// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

/**
 * BrandLogo — AgentCore LLM Gateway mark (portal + center node), soft-blue theme.
 */

interface BrandLogoProps {
  /** Glyph size in px. */
  size?: number;
  /** Unique gradient id suffix when multiple logos render on one page. */
  idSuffix?: string;
  className?: string;
}

export function BrandLogo({ size = 24, idSuffix = 'default', className }: BrandLogoProps) {
  const gid = `gw-portal-${idSuffix}`;
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      width={size}
      height={size}
      viewBox="0 0 48 48"
      aria-hidden="true"
      className={className}
    >
      <defs>
        <linearGradient id={gid} x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stopColor="#0284c7" />
          <stop offset="1" stopColor="#7dd3fc" />
        </linearGradient>
      </defs>
      <rect width="48" height="48" rx="12" fill={`url(#${gid})`} />
      <path
        d="M14 34V18.5c0-3.6 2.9-6.5 6.5-6.5h7c3.6 0 6.5 2.9 6.5 6.5V34"
        fill="none"
        stroke="#ffffff"
        strokeWidth="3.2"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <circle cx="24" cy="24" r="4.2" fill="#ffffff" />
      <circle cx="24" cy="24" r="1.8" fill="#0369a1" />
      <path
        d="M10 24h3.5M34.5 24H38"
        stroke="#e0f2fe"
        strokeWidth="2.4"
        strokeLinecap="round"
      />
    </svg>
  );
}
