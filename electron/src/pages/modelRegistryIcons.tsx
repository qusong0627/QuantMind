import React from 'react';

/**
 * 方形文件夹图标：模型资产库的文件夹区、列表头和模型卡共用。
 *
 * 用内联 SVG 而不是 lucide 的 Folder：产品要求文件夹默认显示“方形文件夹”，
 * 统一的方形轮廓也让左栏在折叠状态下仍能一眼识别。
 */
export const SquareFolderIcon: React.FC<{
  size?: number;
  className?: string;
  title?: string;
}> = ({ size = 16, className, title }) => (
  <svg
    width={size}
    height={size}
    viewBox="0 0 24 24"
    className={className}
    role={title ? 'img' : undefined}
    aria-hidden={title ? undefined : true}
    focusable="false"
  >
    {title ? <title>{title}</title> : null}
    <path
      d="M4 6.5A2.5 2.5 0 0 1 6.5 4h4.1c.66 0 1.3.26 1.77.73L13.66 6H17.5A2.5 2.5 0 0 1 20 8.5v8A2.5 2.5 0 0 1 17.5 19h-11A2.5 2.5 0 0 1 4 16.5v-10Z"
      fill="currentColor"
      fillOpacity="0.16"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinejoin="round"
    />
    <path d="M4 9.25h16" stroke="currentColor" strokeWidth="1.2" opacity="0.45" />
  </svg>
);
