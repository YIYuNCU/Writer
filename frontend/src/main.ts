import { createApp } from "vue";
import { createPinia } from "pinia";
import { createRouter, createWebHashHistory, RouterView } from "vue-router";
import App from "./App.vue";
import "element-plus/es/components/message/style/css";
import "element-plus/es/components/message-box/style/css";
import "element-plus/es/components/dialog/style/css";
import "element-plus/es/components/overlay/style/css";
import "./style.css";
const router = createRouter({
  history: createWebHashHistory(),
  routes: [{ path: "/:book?/:entry?", component: App }],
});
createApp(RouterView).use(createPinia()).use(router).mount("#app");
