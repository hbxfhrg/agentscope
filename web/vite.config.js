import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// 构建产物输出到后端静态目录，base 设成 /web/ 以便 FastAPI 在 /web 下托管。
export default defineConfig({
  plugins: [react()],
  base: "/web/",
  build: {
    outDir: "../app/static/web",
    emptyOutDir: true,
  },
  server: {
    // 开发期把 /api 代理到后端（避免跨域、无需单独配置）
    proxy: { "/api": "http://localhost:8000" },
  },
});
