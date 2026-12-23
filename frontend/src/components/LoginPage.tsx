import { useState, type FormEvent } from "react";
import type { AuthType, LoginReq } from "../types/api";

interface LoginPageProps {
  onSubmit: (req: LoginReq) => Promise<void>;
}

export function LoginPage({ onSubmit }: LoginPageProps) {
  const [name, setName] = useState("主服务器");
  const [host, setHost] = useState("192.168.10.167");
  const [port, setPort] = useState("22");
  const [user, setUser] = useState("root");
  const [authType, setAuthType] = useState<AuthType>("password");
  const [password, setPassword] = useState("");
  const [privateKey, setPrivateKey] = useState("");
  const [message, setMessage] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const numericPort = Number(port);

    if (!name.trim() || !host.trim() || !user.trim()) {
      setMessage("服务器名称、主机地址和用户名不能为空");
      return;
    }
    if (!Number.isInteger(numericPort) || numericPort < 1 || numericPort > 65535) {
      setMessage("SSH 端口必须是 1-65535 之间的整数");
      return;
    }
    if (authType === "password" && !password) {
      setMessage("请输入密码");
      return;
    }
    if (authType === "key" && !privateKey.trim()) {
      setMessage("请输入私钥内容");
      return;
    }

    setSubmitting(true);
    setMessage("正在建立 SSH 连接…");
    try {
      await onSubmit({
        name: name.trim(),
        host: host.trim(),
        port: numericPort,
        user: user.trim(),
        authType,
        ...(authType === "password"
          ? { password }
          : { privateKey: privateKey.trim() }),
      });
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "登录失败");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <main className="login-wrap">
      <form className="login-card" onSubmit={handleSubmit}>
        <div className="brand">OpsDeck · 轻量运维工作台</div>

        <div className="field">
          <label htmlFor="login-name">主服务器名称</label>
          <input
            id="login-name"
            value={name}
            autoComplete="off"
            onChange={(event) => setName(event.target.value)}
          />
        </div>

        <div className="field">
          <label htmlFor="login-host">主服务器地址</label>
          <input
            id="login-host"
            value={host}
            autoComplete="off"
            onChange={(event) => setHost(event.target.value)}
          />
        </div>

        <div className="login-grid">
          <div className="field">
            <label htmlFor="login-port">SSH 端口</label>
            <input
              id="login-port"
              value={port}
              inputMode="numeric"
              onChange={(event) => setPort(event.target.value)}
            />
          </div>
          <div className="field">
            <label htmlFor="login-user">用户名</label>
            <input
              id="login-user"
              value={user}
              autoComplete="username"
              onChange={(event) => setUser(event.target.value)}
            />
          </div>
        </div>

        <div className="field">
          <label>认证方式</label>
          <div className="radios">
            <label>
              <input
                type="radio"
                name="login-auth"
                checked={authType === "password"}
                onChange={() => setAuthType("password")}
              />
              密码
            </label>
            <label>
              <input
                type="radio"
                name="login-auth"
                checked={authType === "key"}
                onChange={() => setAuthType("key")}
              />
              私钥
            </label>
          </div>
        </div>

        {authType === "password" ? (
          <div className="field">
            <label htmlFor="login-password">密码</label>
            <input
              id="login-password"
              type="password"
              value={password}
              autoComplete="current-password"
              onChange={(event) => setPassword(event.target.value)}
            />
          </div>
        ) : (
          <div className="field">
            <label htmlFor="login-key">私钥内容</label>
            <textarea
              id="login-key"
              value={privateKey}
              placeholder="-----BEGIN OPENSSH PRIVATE KEY-----"
              onChange={(event) => setPrivateKey(event.target.value)}
            />
          </div>
        )}

        <div className={`msg ${submitting ? "info" : ""}`} role="status">
          {submitting ? "⟳ " : ""}
          {message}
        </div>

        <button className="btn primary block" type="submit" disabled={submitting}>
          {submitting ? "连接中…" : "登 录"}
        </button>
      </form>
    </main>
  );
}
