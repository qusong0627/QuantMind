/**
 * 报告中心 — 报告档案浏览页（原「技能中心」，已移除提示词库）
 *
 * 布局对齐全站 PAGE_LAYOUT：32px 外框 + 60px 顶栏 + 主体。
 * 主体复用 ReportManagerPage（左：市场/股票文件夹树，支持上传/移动/删除/新建文件夹；
 * 右：PDF 内嵌预览），后端沿用 /api/v1/reports。
 */
import React from 'react';
import { PAGE_LAYOUT } from '../../../config/pageLayout';
import { PageHeader } from '../../../components/layout/PageHeader';
import ReportManagerPage from './ReportManagerPage';

const ReportCenterPage: React.FC = () => (
  <div className={PAGE_LAYOUT.outerClass}>
    <div className={PAGE_LAYOUT.frameClass}>
      <PageHeader
        eyebrow="REPORT CENTER"
        market="CN"
        title="报告中心"
        badge={
          <span className="rounded-full border border-slate-200/70 bg-[#f2f2f7] px-2.5 py-0.5 text-[11px] font-bold text-[#007aff]">
            研究报告归档
          </span>
        }
      />

      <div className="flex flex-1 min-h-0 min-w-0 overflow-hidden">
        <ReportManagerPage embedded />
      </div>
    </div>
  </div>
);

export default ReportCenterPage;
