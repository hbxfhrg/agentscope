import React from "react";
import ReactDOM from "react-dom/client";
import Shell from "./Shell.jsx";
import "reactflow/dist/style.css";
import "./index.css";

// 外壳负责 hash 路由 + 登录门；App / Ops / Settings 各是一个模块页
ReactDOM.createRoot(document.getElementById("root")).render(
  <React.StrictMode>
    <Shell />
  </React.StrictMode>,
);
