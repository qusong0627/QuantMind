/**
 * 报告中心 — 报告档案浏览页（原「技能中心」，已移除提示词库）
 *
 * 布局对齐全站 PAGE_LAYOUT：32px 外框 + 60px 顶栏 + 主体。
 * 主体复用 ReportManagerPage（左：市场/股票文件夹树，支持上传/移动/删除/新建文件夹；
 * 右：PDF 内嵌预览），后端沿用 /api/v1/reports。
 */
import React from 'react';
import { FileText } from 'lucide-react';
import { PAGE_LAYOUT } from '../../../config/pageLayout';
import ReportManagerPage from './ReportManagerPage';

const ReportCenterPage: React.FC = () => (
  <div className={PAGE_LAYOUT.outerClass}>
    <div className={PAGE_LAYOUT.frameClass}>
      <header className={PAGE_LAYOUT.headerClass} style={{ height: `${PAGE_LAYOUT.headerHeight}px` }}>
        <div className="flex items-center gap-3 min-w-0">
          <div className="w-10 h-10 bg-gradient-to-br from-blue-500 to-purple-500 rounded-2xl flex items-center justify-center shadow-lg shrink-0">
            <FileText className="w-5 h-5 text-white" />
          </div>
          <div className="flex items-center gap-2.5 ml-1 min-w-0">
            <h1 className="text-xl font-bold text-slate-800 tracking-tight">报告中心</h1>
            <div className="h-4 w-[1px] bg-slate-200 self-center shrink-0" />
            <span className="text-sm font-medium text-slate-500 truncate">QuantBot 研究报告归档</span>
          </div>
        </div>
      </header>

      <div className="flex flex-1 min-h-0 min-w-0 overflow-hidden">
        <ReportManagerPage embedded />
      </div>
    </div>
  </div>
);

export default ReportCenterPage;
