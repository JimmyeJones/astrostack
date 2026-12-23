import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import * as client from "./api/client";

// jsdom lays nothing out, so nothing overflows here and no scrollbar is drawn.
// What can be pinned is how the sidebar asks for one: the props its ScrollArea
// gets. Mantine's default, `type="hover"`, hid the scrollbar until the pointer
// was over it, so on a laptop-height window Settings and Glossary sat below the
// fold with nothing to say the list went on (full audit 2026-11-26, ux.md bug 2).
const seen: Record<string, unknown>[] = [];
vi.mock("@mantine/core", async (importOriginal) => {
  const real = await importOriginal<typeof import("@mantine/core")>();
  const Spy = Object.assign(
    (props: Record<string, unknown>) => {
      seen.push(props);
      return <real.ScrollArea {...props} />;
    },
    real.ScrollArea,
  );
  return { ...real, ScrollArea: Spy };
});

describe("sidebar scroll", () => {
  it("shows its scrollbar whenever the list is taller than the window", async () => {
    const { App } = await import("./App");
    vi.spyOn(client.api, "listJobs").mockResolvedValue([]);
    vi.spyOn(client.api, "getSystem").mockResolvedValue({ version: "9.9.9" } as never);
    vi.spyOn(client.api, "reprocessStatus").mockResolvedValue({ outdated: 0 } as never);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <MantineProvider>
        <QueryClientProvider client={qc}>
          <MemoryRouter initialEntries={["/"]}>
            <App />
          </MemoryRouter>
        </QueryClientProvider>
      </MantineProvider>,
    );
    expect(screen.getByRole("navigation")).toBeTruthy();
    const nav = seen.find((p) => p["data-testid"] === "nav-scroll");
    expect(nav).toBeTruthy();
    expect(nav!.type).toBe("auto");
  });
});
