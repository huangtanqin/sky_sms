import { Component } from "react";
import type { ReactNode } from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import "./styles.css";

class AppErrorBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  render() {
    if (!this.state.failed) return this.props.children;
    return (
      <main className="login-page">
        <section className="login-card" role="alert">
          <h1>工作台暂时无法显示</h1>
          <div className="login-form">
            <button className="button primary" type="button" onClick={() => window.location.reload()}>重新加载</button>
          </div>
        </section>
      </main>
    );
  }
}

const root = document.getElementById("root");
if (root) createRoot(root).render(<AppErrorBoundary><App /></AppErrorBoundary>);
