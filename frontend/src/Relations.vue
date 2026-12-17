<script setup lang="ts">
import { VueFlow } from "@vue-flow/core";
import "@vue-flow/core/dist/style.css";
import "@vue-flow/core/dist/theme-default.css";
import { computed } from "vue";
import { useWriter } from "./store";
const w = useWriter();
const nodes = computed(() =>
  w.entries
    .filter((e) => e.kind === "character")
    .map((e, i) => ({
      id: e.id,
      label: e.title,
      position: { x: (i % 3) * 240, y: Math.floor(i / 3) * 180 + (i % 2) * 90 },
    })),
);
const edges = computed(() =>
  w.entries
    .filter((e) => e.kind === "relation" && e.meta.from && e.meta.to)
    .map((e) => ({
      id: e.id,
      source: e.meta.from,
      target: e.meta.to,
      label: e.title,
    })),
);
</script>
<template>
  <div style="height: 340px">
    <VueFlow
      :nodes="nodes"
      :edges="edges"
      fit-view-on-init
      :nodes-connectable="false"
    />
  </div>
</template>
