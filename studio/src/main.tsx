import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { createBrowserRouter, RouterProvider } from "react-router-dom";

import "./index.css";
import RootAuth, { WorkspaceShell } from "./App";
import { watchSystemTheme } from "@/lib/theme";
import { ChatScreen } from "@/screens/chat";
import { CompareScreen, ExperimentsScreen } from "@/screens/experiments";
import { CreateInstanceScreen } from "@/screens/create";
import { HubScreen } from "@/screens/hub";
import {
  InstanceCasesPane,
  InstanceConfigure,
  InstanceConversations,
  InstanceDefaultRedirect,
  InstanceDocuments,
  InstanceIndexes,
  InstanceOverview,
  InstanceShell,
  InstanceVersionsPane,
} from "@/screens/instance";
import { IntakeScreen } from "@/screens/intake";
import { KindScreen } from "@/screens/kind";
import { LibraryScreen, OperationScreen } from "@/screens/library";
import { PendingScreen } from "@/screens/pending";
import { RunListScreen, RunSurfaceScreen } from "@/screens/run";
import { RunsScreen } from "@/screens/runs";
import { TraceScreen } from "@/screens/trace";

const router = createBrowserRouter([
  {
    path: "/",
    element: <RootAuth />,
    children: [
      {
        // The workspace shell — chrome for every workspace-level page.
        element: <WorkspaceShell />,
        children: [
          { index: true, element: <HubScreen /> },
          { path: "k/:kind", element: <KindScreen /> },
          { path: "k/:kind/new", element: <CreateInstanceScreen /> },
          { path: "intake", element: <IntakeScreen /> },
          { path: "library", element: <LibraryScreen /> },
          { path: "library/:name", element: <OperationScreen /> },
          { path: "chat", element: <ChatScreen /> },
          { path: "run", element: <RunListScreen /> },
          { path: "run/:a", element: <RunSurfaceScreen /> },
          { path: "run/:a/:b", element: <RunSurfaceScreen /> },
          { path: "runs", element: <RunsScreen /> },
          { path: "runs/:id", element: <TraceScreen /> },
          { path: "experiments", element: <ExperimentsScreen /> },
          { path: "experiments/compare/:baseline/:candidate", element: <CompareScreen /> },
          { path: "pending", element: <PendingScreen /> },
        ],
      },
      {
        // The instance workspace shell — opening an instance replaces the
        // workspace chrome with the instance's own nested nav. Panes are
        // derived from manifest data (lib/instance-nav), never a kind name.
        path: "k/:kind/:name",
        element: <InstanceShell />,
        children: [
          { index: true, element: <InstanceDefaultRedirect /> },
          { path: "overview", element: <InstanceOverview /> },
          { path: "documents", element: <InstanceDocuments /> },
          { path: "indexes", element: <InstanceIndexes /> },
          { path: "cases", element: <InstanceCasesPane /> },
          { path: "configure", element: <InstanceConfigure /> },
          { path: "versions", element: <InstanceVersionsPane /> },
          { path: "conversations", element: <InstanceConversations /> },
        ],
      },
    ],
  },
]);

// The theme applies before first paint so a dark-preference viewer never
// flashes light chrome; while set to "system" it tracks live OS changes.
watchSystemTheme();

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <RouterProvider router={router} />
  </StrictMode>,
);
