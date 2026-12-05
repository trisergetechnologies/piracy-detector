"use client";

import { useEffect, useState } from "react";
import { usePathname } from "next/navigation";
import Sidebar from "@/components/Sidebar";
import { getMe } from "@/lib/api";

export default function AppShell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const isLogin = pathname === "/login";
  const [ready, setReady] = useState(isLogin);
  const [setupError, setSetupError] = useState("");

  useEffect(() => {
    if (isLogin) {
      setReady(true);
      setSetupError("");
      return;
    }
    let cancelled = false;
    getMe()
      .then(() => {
        if (!cancelled) setReady(true);
      })
      .catch((err) => {
        if (cancelled) return;
        const status = err?.response?.status;
        if (status === 401) return;
        setSetupError(
          err?.response?.data?.error || "Cannot reach the API. Try again in a moment."
        );
        setReady(true);
      });
    return () => {
      cancelled = true;
    };
  }, [isLogin]);

  if (isLogin) {
    return <div className="min-h-screen">{children}</div>;
  }

  if (!ready) {
    return (
      <div className="flex min-h-screen items-center justify-center text-sm text-gray-500">
        Checking session…
      </div>
    );
  }

  if (setupError) {
    return (
      <div className="flex min-h-screen items-center justify-center px-6">
        <div className="card max-w-lg text-sm text-gray-700">{setupError}</div>
      </div>
    );
  }

  return (
    <>
      <Sidebar />
      <main className="min-h-screen pl-0 pt-16 lg:pl-[260px] lg:pt-0">
        <div className="mx-auto max-w-7xl px-4 py-8 sm:px-6 lg:px-8">{children}</div>
      </main>
    </>
  );
}
