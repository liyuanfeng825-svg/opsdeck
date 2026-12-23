import { useEffect, useRef } from "react";
import { FitAddon } from "@xterm/addon-fit";
import { Terminal } from "@xterm/xterm";
import "@xterm/xterm/css/xterm.css";

export interface TerminalDimensions {
  cols: number;
  rows: number;
}

export interface TerminalViewHandle {
  write: (data: ArrayBuffer) => void;
  writeNotice: (message: string, isError?: boolean) => void;
  fit: () => void;
  focus: () => void;
  setInputEnabled: (enabled: boolean) => void;
  dimensions: () => TerminalDimensions;
}

interface TerminalSurfaceProps {
  tabId: string;
  active: boolean;
  register: (tabId: string, handle: TerminalViewHandle | null) => void;
  sendInput: (tabId: string, data: string) => void;
  sendResize: (tabId: string, dimensions: TerminalDimensions) => void;
}

const TERMINAL_THEME = {
  background: "#0b0f14",
  foreground: "#d8dee6",
  cursor: "#7ee787",
  cursorAccent: "#0b0f14",
  selectionBackground: "#264f78",
  black: "#10151c",
  red: "#ff7b72",
  green: "#7ee787",
  yellow: "#d29922",
  blue: "#58a6ff",
  magenta: "#bc8cff",
  cyan: "#39c5cf",
  white: "#b1bac4",
  brightBlack: "#6e7681",
  brightRed: "#ffa198",
  brightGreen: "#56d364",
  brightYellow: "#e3b341",
  brightBlue: "#79c0ff",
  brightMagenta: "#d2a8ff",
  brightCyan: "#56d4dd",
  brightWhite: "#f0f6fc",
};

export function TerminalSurface({
  tabId,
  active,
  register,
  sendInput,
  sendResize,
}: TerminalSurfaceProps) {
  const hostRef = useRef<HTMLDivElement>(null);
  const fitRef = useRef<() => void>(() => undefined);
  const focusRef = useRef<() => void>(() => undefined);
  const sendInputRef = useRef(sendInput);
  const sendResizeRef = useRef(sendResize);

  useEffect(() => {
    sendInputRef.current = sendInput;
    sendResizeRef.current = sendResize;
  }, [sendInput, sendResize]);

  useEffect(() => {
    const host = hostRef.current;
    if (!host) {
      return;
    }

    const terminal = new Terminal({
      allowTransparency: false,
      convertEol: false,
      cursorBlink: true,
      cursorStyle: "block",
      disableStdin: true,
      drawBoldTextInBrightColors: true,
      fontFamily:
        '"Cascadia Mono", "JetBrains Mono", Consolas, "Courier New", monospace',
      fontSize: 13,
      lineHeight: 1.2,
      minimumContrastRatio: 1,
      scrollback: 10000,
      theme: TERMINAL_THEME,
    });
    const fitAddon = new FitAddon();
    terminal.loadAddon(fitAddon);
    terminal.open(host);

    let frame = 0;
    const fit = () => {
      window.cancelAnimationFrame(frame);
      frame = window.requestAnimationFrame(() => {
        if (host.clientWidth === 0 || host.clientHeight === 0) {
          return;
        }
        try {
          fitAddon.fit();
        } catch {
          // A hidden or transitioning terminal cannot always be measured.
        }
      });
    };
    const focus = () => terminal.focus();
    const inputDisposable = terminal.onData((data) => {
      sendInputRef.current(tabId, data);
    });
    const resizeDisposable = terminal.onResize(({ cols, rows }) => {
      sendResizeRef.current(tabId, { cols, rows });
    });
    const observer = new ResizeObserver(fit);
    observer.observe(host);

    const handle: TerminalViewHandle = {
      write: (data) => terminal.write(new Uint8Array(data)),
      writeNotice: (message, isError = false) => {
        const color = isError ? "\x1b[31m" : "\x1b[33m";
        terminal.write(`\r\n${color}${message}\x1b[0m\r\n`);
      },
      fit,
      focus,
      setInputEnabled: (enabled) => {
        terminal.options.disableStdin = !enabled;
      },
      dimensions: () => ({ cols: terminal.cols, rows: terminal.rows }),
    };

    fitRef.current = fit;
    focusRef.current = focus;
    register(tabId, handle);
    fit();

    return () => {
      window.cancelAnimationFrame(frame);
      observer.disconnect();
      inputDisposable.dispose();
      resizeDisposable.dispose();
      register(tabId, null);
      fitRef.current = () => undefined;
      focusRef.current = () => undefined;
      terminal.dispose();
    };
  }, [register, tabId]);

  useEffect(() => {
    if (!active) {
      return;
    }
    fitRef.current();
    focusRef.current();
  }, [active]);

  return (
    <div
      className={`terminal-surface ${active ? "active" : ""}`}
      ref={hostRef}
      aria-hidden={!active}
    />
  );
}
