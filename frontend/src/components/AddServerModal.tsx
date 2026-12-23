import { useState } from "react";
import { addServer, testServer } from "../api/client";
import type {
  AddServerReq,
  AuthMode,
  ServerInfo,
} from "../types/api";
import { Modal } from "./Modal";

interface AddServerModalProps {
  onClose: () => void;
  onAdded: (server: ServerInfo) => void;
}

type CredentialType = "password" | "key";
type TestState =
  | { type: "idle" }
  | { type: "testing" }
  | { type: "success"; message: string }
  | { type: "error"; message: string };

export function AddServerModal({ onClose, onAdded }: AddServerModalProps) {
  const [name, setName] = useState("");
  const [host, setHost] = useState("");
  const [port, setPort] = useState("22");
  const [user, setUser] = useState("root");
  const [authMode, setAuthMode] = useState<AuthMode>("reuse");
  const [credentialType, setCredentialType] =
    useState<CredentialType>("password");
  const [password, setPassword] = useState("");
  const [privateKey, setPrivateKey] = useState("");
  const [note, setNote] = useState("生产节点");
  const [saveAsFixed, setSaveAsFixed] = useState(false);
  const [testState, setTestState] = useState<TestState>({ type: "idle" });
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState("");

  const buildBase = () => {
    const numericPort = Number(port);
    if (!name.trim()) {
      throw new Error("服务器名称不能为空");
    }
    if (!host.trim()) {
      throw new Error("主机地址不能为空");
    }
    if (!user.trim()) {
      throw new Error("用户名不能为空");
    }
    if (!Number.isInteger(numericPort) || numericPort < 1 || numericPort > 65535) {
      throw new Error("SSH 端口必须是 1-65535 之间的整数");
    }
    if (authMode === "own" && credentialType === "password" && !password) {
      throw new Error("独立认证需要填写密码");
    }
    if (authMode === "own" && credentialType === "key" && !privateKey.trim()) {
      throw new Error("独立认证需要填写私钥");
    }

    return {
      name: name.trim(),
      host: host.trim(),
      port: numericPort,
      user: user.trim(),
      authMode,
      ...(authMode === "own" && credentialType === "password"
        ? { password }
        : {}),
      ...(authMode === "own" && credentialType === "key"
        ? { privateKey: privateKey.trim() }
        : {}),
      note: note.trim() || undefined,
      saveAsFixed,
    } satisfies AddServerReq;
  };

  const handleTest = async () => {
    setFormError("");
    setTestState({ type: "testing" });
    try {
      const request = buildBase();
      const result = await testServer({
        host: request.host,
        port: request.port,
        user: request.user,
        authMode: request.authMode,
        password: request.password,
        privateKey: request.privateKey,
      });
      setTestState({
        type: "success",
        message: `${result.message}，耗时 ${result.durationMs} ms`,
      });
    } catch (error) {
      setTestState({
        type: "error",
        message: error instanceof Error ? error.message : "连接测试失败",
      });
    }
  };

  const handleSave = async () => {
    setFormError("");
    try {
      const request = buildBase();
      setSaving(true);
      const result = await addServer(request);
      onAdded(result.server);
    } catch (error) {
      setFormError(error instanceof Error ? error.message : "添加服务器失败");
    } finally {
      setSaving(false);
    }
  };

  return (
    <Modal
      title="添加服务器"
      onClose={onClose}
      footer={
        <>
          <button
            className="btn"
            type="button"
            onClick={handleTest}
            disabled={testState.type === "testing" || saving}
          >
            {testState.type === "testing" ? "测试中…" : "测试连接"}
          </button>
          <button className="btn" type="button" onClick={onClose}>
            取消
          </button>
          <button
            className="btn primary"
            type="button"
            onClick={handleSave}
            disabled={saving}
          >
            {saving ? "保存中…" : "保存"}
          </button>
        </>
      }
    >
      <div className="row">
        <label htmlFor="server-name">名称</label>
        <input
          id="server-name"
          value={name}
          placeholder="web-01"
          onChange={(event) => setName(event.target.value)}
        />
      </div>
      <div className="row">
        <label htmlFor="server-host">主机地址</label>
        <input
          id="server-host"
          value={host}
          placeholder="10.20.1.21"
          onChange={(event) => setHost(event.target.value)}
        />
      </div>
      <div className="modal-grid">
        <div className="row">
          <label htmlFor="server-port">SSH 端口</label>
          <input
            id="server-port"
            value={port}
            inputMode="numeric"
            onChange={(event) => setPort(event.target.value)}
          />
        </div>
        <div className="row">
          <label htmlFor="server-user">用户名</label>
          <input
            id="server-user"
            value={user}
            onChange={(event) => setUser(event.target.value)}
          />
        </div>
      </div>
      <div className="row">
        <label>认证方式</label>
        <div className="radio-line">
          <label>
            <input
              type="radio"
              name="auth-mode"
              checked={authMode === "reuse"}
              onChange={() => setAuthMode("reuse")}
            />
            复用主连接凭据
          </label>
          <label>
            <input
              type="radio"
              name="auth-mode"
              checked={authMode === "own"}
              onChange={() => setAuthMode("own")}
            />
            独立凭据
          </label>
        </div>
        <div className="tip">
          {authMode === "reuse"
            ? "复用：沿用登录主服务器时填写的账号与认证信息。"
            : "独立：仅为这台服务器保存本次填写的认证信息。"}
        </div>
      </div>

      {authMode === "own" && (
        <>
          <div className="row">
            <label>凭据类型</label>
            <div className="radio-line">
              <label>
                <input
                  type="radio"
                  name="credential-type"
                  checked={credentialType === "password"}
                  onChange={() => setCredentialType("password")}
                />
                密码
              </label>
              <label>
                <input
                  type="radio"
                  name="credential-type"
                  checked={credentialType === "key"}
                  onChange={() => setCredentialType("key")}
                />
                私钥
              </label>
            </div>
          </div>
          {credentialType === "password" ? (
            <div className="row">
              <label htmlFor="server-password">密码</label>
              <input
                id="server-password"
                type="password"
                value={password}
                onChange={(event) => setPassword(event.target.value)}
              />
            </div>
          ) : (
            <div className="row">
              <label htmlFor="server-key">私钥内容</label>
              <textarea
                id="server-key"
                value={privateKey}
                placeholder="-----BEGIN OPENSSH PRIVATE KEY-----"
                onChange={(event) => setPrivateKey(event.target.value)}
              />
            </div>
          )}
        </>
      )}

      <div className="row">
        <label htmlFor="server-note">备注</label>
        <input
          id="server-note"
          value={note}
          onChange={(event) => setNote(event.target.value)}
        />
      </div>

      <div className="row">
        <label>保存方式</label>
        <div className="checks">
          <label>
            <input
              type="checkbox"
              checked={saveAsFixed}
              onChange={(event) => setSaveAsFixed(event.target.checked)}
            />
            保存为固定配置，登录主服务器后自动连接
          </label>
        </div>
        <div className="tip">
          {saveAsFixed
            ? "该服务器会加密保存配置，以后随主服务器登录自动连接。"
            : "不勾选时仅加入当前登录会话，注销后不会保留。"}
        </div>
      </div>

      <div className="form-feedback" role="status">
        {formError && <span className="err">× {formError}</span>}
        {!formError && testState.type === "testing" && (
          <span className="warn-text">⟳ 正在测试连接…</span>
        )}
        {!formError && testState.type === "success" && (
          <span className="ok">✓ {testState.message}</span>
        )}
        {!formError && testState.type === "error" && (
          <span className="err">× {testState.message}</span>
        )}
      </div>
    </Modal>
  );
}
