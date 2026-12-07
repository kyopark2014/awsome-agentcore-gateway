// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import type { Metadata } from 'next';
import localFont from 'next/font/local';
import { GeistMono } from 'geist/font/mono';
import { cookies } from 'next/headers';
import { getMessages } from 'next-intl/server';
import { NextIntlClientProvider } from 'next-intl';
import '@/app/globals.css';

// 본문/UI 기본 — Pretendard Variable(한/영 메트릭 호환, self-host). 시스템 기본
// 폰트를 쓰던 것을 고정해 OS 별 자형 차이로 '짜임새'가 깨지던 근본 원인 해소(§60).
const pretendard = localFont({
  src: './fonts/PretendardVariable.woff2',
  variable: '--font-sans',
  display: 'swap',
  weight: '45 920', // variable axis 범위
});
import { getServerSession } from '@/lib/serverSession';
import { Sidebar } from '@/components/layout/Sidebar';
import { Header } from '@/components/layout/Header';
import { ToastProvider } from '@/components/common/ToastProvider';
import { ThemeProvider } from '@/components/common/ThemeProvider';

export const metadata: Metadata = {
  title: 'AgentCore LLM Gateway Admin',
  description: 'AgentCore Gateway 사용량 대시보드 — 사용자별 토큰·비용·API path 집계',
  icons: {
    icon: [{ url: '/favicon.svg', type: 'image/svg+xml' }],
    apple: [{ url: '/apple-icon.svg', type: 'image/svg+xml' }],
  },
};

export default async function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  // Session may be null if unauthenticated or malformed (middleware handles redirect)
  const cookieStore = cookies();
  const session = await getServerSession();

  const messages = await getMessages();
  const locale = cookieStore.get('locale')?.value || 'ko';

  return (
    <html
      lang={locale}
      suppressHydrationWarning
      className={`${pretendard.variable} ${GeistMono.variable}`}
    >
      <body>
        <ThemeProvider>
          <NextIntlClientProvider messages={messages} locale={locale}>
            <ToastProvider>
              <div className="flex h-screen bg-background">
                <Sidebar role={session?.role} />
                <div className="flex flex-col flex-1 overflow-hidden">
                  <Header session={session} />
                  <main className="aurora-bg flex-1 overflow-auto p-6">
                    {children}
                  </main>
                </div>
              </div>
            </ToastProvider>
          </NextIntlClientProvider>
        </ThemeProvider>
      </body>
    </html>
  );
}
