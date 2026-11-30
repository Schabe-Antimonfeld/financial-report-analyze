import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig({
  plugins: [vue()],
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8000', // 你后端运行的地址
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/api/, ''), // 把 /api 前缀去掉，直接请求 FastAPI 的路由
      },
    },
  },
})