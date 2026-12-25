import { useEffect, useState } from "react";

/** The page lives in the URL hash: "#/runs?agent_name=codex", "#/runs/<id>".
 * A hash change does not reload the page or hit the server, so this is a router in a
 * dozen lines -- no routing library needed for four pages. It also means every view,
 * filters included, is a link you can copy. */
export interface Route {
  path: string[];
  params: URLSearchParams;
}

function parse(): Route {
  const raw = window.location.hash.replace(/^#\/?/, "");
  const [path, query] = raw.split("?");
  return { path: path ? path.split("/").filter(Boolean) : [], params: new URLSearchParams(query ?? "") };
}

export function useRoute(): Route {
  const [route, setRoute] = useState(parse);
  useEffect(() => {
    const onChange = () => setRoute(parse());
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);
  return route;
}

export function href(path: string, params: Record<string, string | undefined> = {}): string {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) if (value) query.set(key, value);
  return "#/" + path + (query.size ? "?" + query.toString() : "");
}

export interface Loaded<T> {
  data: T | undefined;
  error: string | undefined;
  loading: boolean;
}

/** Fetch whenever `key` changes. While a refetch is in flight the PREVIOUS data stays on
 * screen (the page dims it) instead of flashing a spinner, and a response that arrives
 * after a newer request started is ignored, so a slow old answer can never overwrite a
 * fast new one. */
export function useFetch<T>(load: () => Promise<T>, key: string): Loaded<T> {
  const [state, setState] = useState<Loaded<T>>({ data: undefined, error: undefined, loading: true });
  useEffect(() => {
    let current = true;
    setState((previous) => ({ ...previous, loading: true }));
    load().then(
      (data) => current && setState({ data, error: undefined, loading: false }),
      (error: Error) => current && setState((previous) => ({ ...previous, error: error.message, loading: false })),
    );
    return () => {
      current = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  return state;
}
