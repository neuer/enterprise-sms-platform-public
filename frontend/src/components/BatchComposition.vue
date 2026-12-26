<script setup lang="ts">
import type { BatchItem } from "../api/queries"
import { composePct, describeCompose, terminalUnsent } from "../lib/batchDisplay"

defineProps<{ row: BatchItem }>()
</script>

<template>
  <div class="compose" role="img" :aria-label="describeCompose(row)">
    <i class="compose-p" :style="{ width: composePct(row.pending, row) }"></i>
    <i class="compose-s" :style="{ width: composePct(row.sent, row) }"></i>
    <i class="compose-d" :style="{ width: composePct(row.delivered, row) }"></i>
    <i class="compose-f" :style="{ width: composePct(row.failed, row) }"></i>
    <i class="compose-u" :style="{ width: composePct(row.unknown, row) }"></i>
    <i class="compose-o" :style="{ width: composePct(row.other, row) }"></i>
    <i class="compose-x" :style="{ width: composePct(terminalUnsent(row), row) }"></i>
  </div>
</template>
