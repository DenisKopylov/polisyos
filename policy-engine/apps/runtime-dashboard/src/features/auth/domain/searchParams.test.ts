import { parseLoginSearchParams } from "@/features/auth/domain/searchParams";

describe("parseLoginSearchParams", () => {
  it("keeps safe relative next targets", () => {
    expect(parseLoginSearchParams("/login?next=/runs/run-1/overview")).toEqual({
      next: "/runs/run-1/overview",
    });
  });

  it("preserves only recognized runtime session reasons", () => {
    expect(
      parseLoginSearchParams(
        "/login?next=%2Fcompose&reason=runtime_unauthorized",
      ),
    ).toEqual({ next: "/compose", reason: "runtime_unauthorized" });
    expect(
      parseLoginSearchParams(
        "/login?next=%2Fcompose&reason=auth_refresh_failed",
      ),
    ).toEqual({ next: "/compose", reason: "auth_refresh_failed" });
    expect(
      parseLoginSearchParams("/login?next=%2Fcompose&reason=forged"),
    ).toEqual({ next: "/compose" });
  });

  it("falls back to home for unsafe targets", () => {
    expect(parseLoginSearchParams("/login?next=https://evil.example")).toEqual({
      next: "/",
    });
    expect(parseLoginSearchParams("/login?next=//evil.example")).toEqual({
      next: "/",
    });
  });
});
