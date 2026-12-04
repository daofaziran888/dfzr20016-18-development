<template>
  <div class="app-shell">
    <aside class="app-side">
      <h1 class="app-title">客服意图自动分拣台</h1>
      <nav class="nav-list">
        <RouterLink v-for="item in navItems" :key="item.path" :to="item.path" class="nav-item">
          {{ item.label }}
        </RouterLink>
      </nav>
    </aside>
    <main class="app-main">
      <header class="app-head">
        <span class="head-desc">客服人员将用户咨询文本输入分拣台，系统基于本地规则匹配和文本相似度计算自动预测意图分类，低置信度转人工复核，复核结果回流参与下一次匹配优化。</span>
      </header>
      <RouterView :key="$route.path" />
    </main>
  </div>
</template>

<script setup lang="ts">
const navItems = [{ label: "运营概览", path: "/" }, { label: "咨询登记", path: "/inquiry" }, { label: "意图预测", path: "/intent_predict" }, { label: "人工复核", path: "/human_review" }, { label: "批量重估", path: "/reeval" }, { label: "意图分类", path: "/category" }, { label: "关键词库", path: "/keyword_lib" }, { label: "相似案例", path: "/similar_case" }, { label: "用户反馈", path: "/feedback" }, { label: "转接路由", path: "/routing" }, { label: "模型统计", path: "/model_stats" }, { label: "批量导入", path: "/batch_load" }, { label: "坐席管理", path: "/agent" }, { label: "升级报送", path: "/escalation" }, { label: "应答模板", path: "/template_reply" }, { label: "响应时效", path: "/sla" }, { label: "质检抽样", path: "/quality" }, { label: "知识条目", path: "/knowledge" }, { label: "标注工具", path: "/label_tool" }, { label: "阈值配置", path: "/threshold" }]
</script>
