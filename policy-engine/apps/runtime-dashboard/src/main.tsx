import React from "react";
import ReactDOM from "react-dom/client";
import "@fontsource/ibm-plex-mono/400.css";
import "@fontsource/ibm-plex-mono/500.css";
import "@fontsource/manrope/400.css";
import "@fontsource/manrope/500.css";
import "@fontsource/manrope/600.css";
import "@fontsource/manrope/700.css";
import "@fontsource/manrope/800.css";
import { registerSW } from "virtual:pwa-register";

import App from "./app/App";
import { AppProviders } from "./app/providers/AppProviders";
import "@/shared/i18n/typography/plexCyrillicFix.css";
import "./styles.css";

if (typeof window !== "undefined" && !window.__RUNTIME_DASHBOARD_TEST__) {
  registerSW({
    immediate: false,
  });
}

ReactDOM.createRoot(document.getElementById("root") as HTMLElement).render(
  <React.StrictMode>
    <AppProviders>
      <App />
    </AppProviders>
  </React.StrictMode>,
);
