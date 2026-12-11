/**
 * 策略模板选择弹窗
 * 打开时实时从后端加载模板列表，选中后自动关闭。
 */

import React, { useEffect, useState, useCallback, useMemo } from 'react';
import {
  X,
  RefreshCw,
  Loader2,
  Check,
  Lightbulb,
  Award,
  Shield,
  BookOpen,
  AlertTriangle,
  Folder,
} from 'lucide-react';
import {
  groupStrategyTemplateSections,
  StrategyTemplate,
  StrategyTemplateSection,
} from '../../data/qlibStrategyTemplates';
import { strategyTemplateService } from '../../features/strategy-wizard/services/strategyTemplateService';
import { registerRuntimeTemplates } from '../../shared/qlib/strategyParams';

type TemplateCategory = 'all' | 'basic' | 'advanced' | 'risk_control';

interface StrategyTemplateModalProps {
  isOpen: boolean;
  currentTemplateId?: string;
  onSelect: (template: StrategyTemplate) => void;
  onClose: () => void;
}

export const StrategyTemplateModal: React.FC<StrategyTemplateModalProps> = ({
  isOpen,
  currentTemplateId,
  onSelect,
  onClose,
}) => {
  const [templates, setTemplates] = useState<StrategyTemplate[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  const [hasError, setHasError] = useState(false);
  const [category, setCategory] = useState<TemplateCategory>('all');

  const loadTemplates = useCallback(async (forceRefresh = false) => {
    setIsLoading(true);
    setHasError(false);
    try {
      // forceRefresh 时绕过 sessionStorage 缓存，直接拉后端最新数据
      const data = forceRefresh
        ? await strategyTemplateService.refresh()
        : await strategyTemplateService.getTemplates();

      // 前端兜底排序：按难度排序 (入门 -> 中级 -> 高级)，相同难度按 id 排序
      const difficultyWeight: Record<string, number> = {
        beginner: 1,
        intermediate: 2,
        advanced: 3,
      };

      const sortedData = [...data].sort((a, b) => {
        const weightA = difficultyWeight[a.difficulty] || 9;
        const weightB = difficultyWeight[b.difficulty] || 9;
        if (weightA !== weightB) return weightA - weightB;
        return a.id.localeCompare(b.id);
      });

      setTemplates(sortedData);
      registerRuntimeTemplates(sortedData);
    } catch {
      setHasError(true);
    } finally {
      setIsLoading(false);
    }
  }, []);

  // 每次弹窗打开时实时拉取后端数据
  useEffect(() => {
    if (isOpen) {
      loadTemplates(true);
    }
  }, [isOpen, loadTemplates]);

  // ESC 关闭
  useEffect(() => {
    if (!isOpen) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('keydown', handleKeyDown);
    return () => document.removeEventListener('keydown', handleKeyDown);
  }, [isOpen, onClose]);

  // 通用策略置顶；多级目录（如 港股策略/核心）收进第一级分组，避免子目录过多把通用策略挤下去。
  // 必须在 isOpen 早退之前调用，否则打开弹窗时 hook 数量会比上一轮多。
  const { filtered, sections } = useMemo(() => {
    const filteredList =
      category === 'all' ? templates : templates.filter((t) => t.category === category);
    return { filtered: filteredList, sections: groupStrategyTemplateSections(filteredList) };
  }, [templates, category]);

  const sectionCount = (section: StrategyTemplateSection) =>
    section.items.length + section.children.reduce((sum, child) => sum + child.items.length, 0);

  if (!isOpen) return null;

  const handleSelect = (template: StrategyTemplate) => {
    onSelect(template);
    onClose();
  };

  const difficultyLabel = (d: StrategyTemplate['difficulty']) =>
    d === 'beginner' ? '入门' : d === 'intermediate' ? '中级' : '高级';

  const difficultyColor = (d: StrategyTemplate['difficulty']) =>
    d === 'beginner'
      ? 'bg-emerald-100 text-emerald-700'
      : d === 'intermediate'
      ? 'bg-amber-100 text-amber-700'
      : 'bg-red-100 text-red-700';

  const categoryLabel = (c: StrategyTemplate['category']) =>
    c === 'basic' ? '基础' : c === 'advanced' ? '高级' : '风控';

  const categoryColor = (c: StrategyTemplate['category']) =>
    c === 'basic'
      ? 'bg-indigo-100 text-indigo-700'
      : c === 'advanced'
      ? 'bg-indigo-100 text-indigo-700'
      : 'bg-orange-100 text-orange-700';

  const renderTemplateGrid = (items: StrategyTemplate[]) => (
    <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
      {items.map((template) => {
        const isSelected = template.id === currentTemplateId;
        return (
          <div
            key={template.id}
            onClick={() => handleSelect(template)}
            className={`relative p-4 rounded-2xl border-2 cursor-pointer transition-all select-none ${
              isSelected
                ? 'border-emerald-400 bg-emerald-50 shadow-md'
                : 'border-slate-200 hover:border-indigo-300 hover:bg-indigo-50/30 hover:shadow-sm'
            }`}
          >
            {isSelected && (
              <div className="absolute top-3 right-3 w-5 h-5 bg-emerald-500 rounded-full flex items-center justify-center">
                <Check className="w-3 h-3 text-white" />
              </div>
            )}
            <div className="flex items-start gap-2 mb-2 pr-6">
              <div className="flex-1 min-w-0">
                <h4 className="font-semibold text-slate-800 text-sm truncate">{template.name}</h4>
              </div>
            </div>
            <div className="flex gap-1.5 mb-2">
              <span className={`text-xs px-2 py-0.5 rounded-full font-medium ${difficultyColor(template.difficulty)}`}>
                {difficultyLabel(template.difficulty)}
              </span>
              <span className={`text-xs px-2 py-0.5 rounded-full font-medium ${categoryColor(template.category)}`}>
                {categoryLabel(template.category)}
              </span>
            </div>
            <p className="text-xs text-slate-500 leading-relaxed line-clamp-2">{template.description}</p>
            {template.params.length > 0 && (
              <div className="mt-2.5 pt-2.5 border-t border-slate-100">
                <p className="text-xs text-slate-400 mb-1.5">可调参数</p>
                <div className="flex flex-wrap gap-1.5">
                  {template.params.slice(0, 4).map((param) => (
                    <span
                      key={param.name}
                      className="text-xs bg-slate-100 text-slate-600 px-2 py-0.5 rounded-lg"
                    >
                      {param.name}
                      {param.default !== undefined && (
                        <span className="text-indigo-500 ml-0.5">={param.default}</span>
                      )}
                    </span>
                  ))}
                  {template.params.length > 4 && (
                    <span className="text-xs text-slate-400 px-1 py-0.5">
                      +{template.params.length - 4} 更多
                    </span>
                  )}
                </div>
              </div>
            )}
          </div>
        );
      })}
    </div>
  );

  return (
    /* 遮罩层 */
    <div
      className="fixed inset-0 z-50 flex items-center justify-center p-4"
      style={{ backgroundColor: 'rgba(0,0,0,0.45)' }}
      onClick={onClose}
    >
      {/* 弹窗主体 */}
      <div
        className="bg-white rounded-2xl shadow-2xl w-full max-w-3xl max-h-[85vh] flex flex-col"
        onClick={(e) => e.stopPropagation()}
      >
        {/* 头部 */}
        <div className="flex items-center justify-between px-5 py-4 border-b border-slate-200 flex-shrink-0">
          <div className="flex items-center gap-2">
            <BookOpen className="w-5 h-5 text-indigo-600" />
            <h2 className="text-base font-semibold text-slate-800">选择策略模板</h2>
            {templates.length > 0 && (
              <span className="text-xs text-slate-400">共 {templates.length} 个模板</span>
            )}
          </div>
          <div className="flex items-center gap-2">
            <button
              onClick={() => loadTemplates(true)}
              disabled={isLoading}
              title="从后端刷新最新模板"
              className="p-1.5 text-slate-400 hover:text-indigo-600 hover:bg-indigo-50 rounded-xl transition-colors disabled:opacity-40"
            >
              <RefreshCw className={`w-4 h-4 ${isLoading ? 'animate-spin' : ''}`} />
            </button>
            <button
              onClick={onClose}
              className="p-1.5 text-slate-400 hover:text-slate-700 hover:bg-slate-100 rounded-xl transition-colors"
            >
              <X className="w-4 h-4" />
            </button>
          </div>
        </div>

        {/* 分类筛选 */}
        <div className="flex gap-2 px-5 py-3 border-b border-slate-100 flex-shrink-0 flex-wrap">
          {(
            [
              { key: 'all', label: '全部', icon: null, active: 'bg-indigo-500 text-white', inactive: 'bg-slate-100 text-slate-600' },
              { key: 'basic', label: '基础策略', icon: <Lightbulb className="w-3.5 h-3.5" />, active: 'bg-emerald-500 text-white', inactive: 'bg-slate-100 text-slate-600' },
              { key: 'advanced', label: '高级策略', icon: <Award className="w-3.5 h-3.5" />, active: 'bg-indigo-500 text-white', inactive: 'bg-slate-100 text-slate-600' },
              { key: 'risk_control', label: '风控策略', icon: <Shield className="w-3.5 h-3.5" />, active: 'bg-orange-500 text-white', inactive: 'bg-slate-100 text-slate-600' },
            ] as const
          ).map(({ key, label, icon, active, inactive }) => (
            <button
              key={key}
              onClick={() => setCategory(key as TemplateCategory)}
              className={`px-3 py-1.5 text-xs rounded-full font-medium transition-colors flex items-center gap-1 ${
                category === key ? active : `${inactive} hover:bg-slate-200`
              }`}
            >
              {icon}
              {label}
              {key !== 'all' && templates.length > 0 && (
                <span className={`ml-0.5 opacity-75`}>
                  ({templates.filter((t) => t.category === key).length})
                </span>
              )}
            </button>
          ))}
        </div>

        {/* 模板列表 */}
        <div className="flex-1 overflow-y-auto p-5 custom-scrollbar">
          {isLoading && templates.length === 0 ? (
            <div className="flex flex-col items-center justify-center py-16 text-slate-400">
              <Loader2 className="w-8 h-8 animate-spin mb-3 text-indigo-500" />
              <p className="text-sm">正在从后端加载最新模板...</p>
            </div>
          ) : hasError && templates.length === 0 ? (
            <div className="flex flex-col items-center justify-center py-16 text-slate-400">
              <AlertTriangle className="w-8 h-8 mb-3 text-amber-500" />
              <p className="text-sm text-slate-600 mb-3">模板加载失败，请检查网络连接或后端模板服务</p>
              <button
                onClick={() => loadTemplates(true)}
                className="px-4 py-2 text-sm bg-indigo-500 text-white rounded-xl hover:bg-indigo-600 transition-colors"
              >
                重新加载
              </button>
            </div>
          ) : filtered.length === 0 ? (
            <div className="flex flex-col items-center justify-center py-16 text-slate-400">
              <BookOpen className="w-8 h-8 mb-3 opacity-40" />
              <p className="text-sm">该分类暂无模板</p>
            </div>
          ) : (
            <div className="space-y-6">
              {sections.map((section) => (
                <div key={section.label}>
                  <div className="flex items-center gap-1.5 mb-2 px-0.5">
                    <Folder className="w-3.5 h-3.5 text-slate-400" />
                    <span className="text-xs font-medium text-slate-600 truncate">{section.label}</span>
                    <span className="text-xs text-slate-400">({sectionCount(section)})</span>
                  </div>
                  {section.items.length > 0 && renderTemplateGrid(section.items)}
                  {section.children.map((child) => (
                    <div key={child.label} className={section.items.length > 0 ? 'mt-4' : 'mt-2'}>
                      <div className="flex items-center gap-1.5 mb-2 px-0.5">
                        <Folder className="w-3.5 h-3.5 text-slate-400" />
                        <span className="text-xs font-medium text-slate-500 truncate">{child.label}</span>
                        <span className="text-xs text-slate-400">({child.items.length})</span>
                      </div>
                      {renderTemplateGrid(child.items)}
                    </div>
                  ))}
                </div>
              ))}
            </div>
          )}
        </div>

        {/* 底部提示 */}
        <div className="px-5 py-3 border-t border-slate-100 flex-shrink-0 bg-slate-50/50 rounded-b-2xl">
          <p className="text-xs text-slate-400">点击模板卡片即可选中并关闭此窗口</p>
        </div>
      </div>
    </div>
  );
};
