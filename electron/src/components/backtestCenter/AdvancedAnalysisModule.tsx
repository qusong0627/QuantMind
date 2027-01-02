/**
 * 高级分析模块
 *
 * 功能：
 * - 选择回测记录
 * - 深度性能分析
 * - 多维度图表展示
 */

import React, { useState } from 'react';
import { Search, TrendingUp } from 'lucide-react';

export const AdvancedAnalysisModule: React.FC = () => {
  const [selectedBacktestId, setSelectedBacktestId] = useState<string>('');

  return (
    <div className="p-6 space-y-6">
      {/* 选择器 */}
      <div className="bg-white rounded-2xl border border-slate-200 p-6">
        <h3 className="text-lg font-semibold text-slate-800 mb-4">选择回测记录</h3>
        <div className="flex gap-3">
          <input
            type="text"
            value={selectedBacktestId}
            onChange={(e) => setSelectedBacktestId(e.target.value)}
            placeholder="输入回测ID或选择历史记录"
            className="flex-1 px-3 py-2 bg-white border border-slate-300 rounded-2xl text-slate-800 focus:outline-none focus:border-[#007aff]/50/50"
          />
          <button className="px-6 py-2 bg-[#f2f2f7] text-[#007aff] rounded-2xl hover:bg-[#e5e5ea] transition-colors flex items-center gap-2">
            <Search className="w-4 h-4" />
            加载分析
          </button>
        </div>
      </div>

      {/* 空状态 */}
      <div className="flex items-center justify-center py-20">
        <div className="text-center">
          <div className="w-20 h-20 bg-[#f2f2f7] rounded-full flex items-center justify-center mx-auto mb-4">
            <TrendingUp className="w-10 h-10 text-pink-500" />
          </div>
          <h3 className="text-lg font-medium text-slate-800 mb-2">高级分析</h3>
          <p className="text-sm text-slate-600 max-w-md">
            选择一个回测记录以查看详细的性能分析报告
          </p>
        </div>
      </div>
    </div>
  );
};
