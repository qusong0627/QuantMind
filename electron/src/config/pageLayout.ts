export const PAGE_LAYOUT = {
  outerClass: 'w-full h-full bg-gradient-to-br from-[#fffdfa] via-[#f8fafc] to-[#f2f7ff] p-6 flex flex-col overflow-hidden',
  frameClass: 'bg-white/95 border border-white/90 shadow-[0_24px_70px_-32px_rgba(30,41,59,0.22)] w-full h-full rounded-[32px] flex flex-col overflow-hidden',
  headerClass: 'flex-shrink-0 bg-white border-b border-slate-200/70 px-6 flex items-center justify-between z-10',
  headerHeight: 60,
  sidebarWidth: 240,
  breadcrumbClass: 'px-6 py-3 border-b border-slate-200/70 bg-slate-50/50',
  contentOuterClass: 'px-6 py-4',
  contentInnerClass: 'max-w-7xl mx-auto h-full',
  scrollContainerClass: 'flex-1 overflow-auto custom-scrollbar',
} as const;
