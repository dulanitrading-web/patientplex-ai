"use client";

import { usePathname } from "next/navigation";
import Link from "next/link";
import clsx from "clsx";
import {
  LayoutDashboard, BarChart3, Calendar, MessageCircle, Globe,
  Phone, TrendingUp, Settings, CreditCard, LogOut, Menu, X, Users,
  MapPin, LineChart, Search, Stethoscope, ChevronDown, Building2,
} from "lucide-react";
import { useState } from "react";
import { useAuth } from "@/context/auth";
import Avatar from "@/components/ui/Avatar";
import NotificationBell from "@/components/ui/NotificationBell";
import Logo from "@/components/Logo";
import AIChatWidget from "@/components/ui/AIChatWidget";

const NAV_SECTIONS = [
  {
    label: "",
    items: [
      { href: "/dashboard", label: "Overview", icon: LayoutDashboard },
      { href: "/dashboard/appointments", label: "Appointments", icon: Calendar },
      { href: "/dashboard/campaigns", label: "Campaigns", icon: TrendingUp },
      { href: "/dashboard/patients", label: "Patients", icon: Users },
    ],
  },
  {
    label: "Marketing",
    collapsible: true,
    items: [
      { href: "/dashboard/analytics", label: "Analytics", icon: BarChart3 },
      { href: "/dashboard/conversions", label: "Funnel", icon: BarChart3 },
      { href: "/dashboard/landing-pages", label: "Landing Pages", icon: Globe },
    ],
  },
  {
    label: "Clinic",
    collapsible: true,
    items: [
      { href: "/dashboard/conversations", label: "WhatsApp", icon: MessageCircle },
      { href: "/dashboard/calls", label: "Calls", icon: Phone },
      { href: "/dashboard/staff", label: "Staff", icon: Stethoscope },
    ],
  },
  {
    label: "Channels",
    collapsible: true,
    items: [
      { href: "/dashboard/google-business", label: "Google Business", icon: MapPin },
      { href: "/dashboard/ga4", label: "GA4 Analytics", icon: LineChart },
      { href: "/dashboard/seo", label: "Website SEO", icon: Search },
    ],
  },
  {
    label: "",
    items: [
      { href: "/dashboard/organization", label: "Organization", icon: Building2 },
      { href: "/dashboard/billing", label: "Billing", icon: CreditCard },
      { href: "/dashboard/settings", label: "Settings", icon: Settings },
    ],
  },
];

export default function DashboardLayout({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const { doctor, logout } = useAuth();
  const [sidebarOpen, setSidebarOpen] = useState(false);

  // Track which collapsible sections are expanded
  const [expandedSections, setExpandedSections] = useState<Record<string, boolean>>(() => {
    // Auto-expand the section containing the current page
    const expanded: Record<string, boolean> = {};
    for (const section of NAV_SECTIONS) {
      if (section.label && (section as any).collapsible) {
        const isActive = section.items.some((item) => pathname === item.href || (item.href !== "/dashboard" && pathname.startsWith(item.href)));
        if (isActive) expanded[section.label] = true;
      }
    }
    return expanded;
  });

  return (
    <div className="min-h-screen bg-[#FAFAF8] flex">
      {/* Sidebar */}
      <aside className={clsx(
        "fixed inset-y-0 left-0 z-30 w-60 bg-white border-r border-slate-200 flex flex-col transition-transform duration-200",
        "lg:translate-x-0 lg:static",
        sidebarOpen ? "translate-x-0" : "-translate-x-full",
      )}>
        {/* Logo */}
        <div className="h-16 flex items-center gap-2.5 px-4 border-b border-slate-200 shrink-0">
          <Logo size={28} />
          <span className="font-semibold text-slate-900 tracking-tight">PatientPlex</span>
          <button onClick={() => setSidebarOpen(false)} className="ml-auto lg:hidden text-slate-500 hover:text-slate-900" aria-label="Close sidebar">
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Nav */}
        <nav className="flex-1 px-2 py-3 overflow-y-auto" aria-label="Dashboard navigation">
          {NAV_SECTIONS.map((section, si) => {
            const isCollapsible = !!(section as any).collapsible;
            const isExpanded = !isCollapsible || expandedSections[section.label] || false;
            return (
            <div key={si} className={section.label ? "mt-3 first:mt-0" : ""}>
              {section.label && (
                isCollapsible ? (
                  <button
                    onClick={() => setExpandedSections((prev) => ({ ...prev, [section.label]: !prev[section.label] }))}
                    className="w-full flex items-center justify-between px-3 mb-1 text-[10px] font-semibold text-slate-400 uppercase tracking-wider hover:text-slate-600 transition-colors"
                  >
                    {section.label}
                    <ChevronDown className={`w-3 h-3 transition-transform ${isExpanded ? "rotate-180" : ""}`} />
                  </button>
                ) : (
                  <div className="px-3 mb-1 text-[10px] font-semibold text-slate-400 uppercase tracking-wider">
                    {section.label}
                  </div>
                )
              )}
              {isExpanded && <div className="space-y-0.5">
                {section.items.map((item) => {
                  const active = pathname === item.href || (item.href !== "/dashboard" && pathname.startsWith(item.href));
                  return (
                    <Link key={item.href} href={item.href} onClick={() => setSidebarOpen(false)}>
                      <div className={clsx(
                        "flex items-center gap-3 px-3 py-2 rounded-lg text-sm font-medium transition-all duration-150",
                        active
                          ? "bg-emerald-50 text-emerald-700 border-l-2 border-emerald-500"
                          : "text-slate-600 hover:text-slate-900 hover:bg-slate-100 border-l-2 border-transparent",
                      )}>
                        <item.icon className="w-4 h-4 shrink-0" />
                        {item.label}
                      </div>
                    </Link>
                  );
                })}
              </div>}
            </div>
          );
          })}
        </nav>

        {/* Doctor info + logout */}
        <div className="px-3 py-3 border-t border-slate-200 shrink-0">
          <div className="flex items-center gap-2.5 px-2 mb-2">
            {doctor?.clinic_logo ? (
              <img src={doctor.clinic_logo} alt="" className="w-8 h-8 rounded-full object-cover shrink-0" />
            ) : (
              <Avatar name={doctor?.full_name || "D"} size="sm" />
            )}
            <div className="min-w-0 flex-1">
              <div className="text-sm font-medium text-slate-900 truncate">{doctor?.full_name || "Doctor"}</div>
              <div className="text-xs text-slate-500 truncate">{doctor?.clinic_name || doctor?.email}</div>
            </div>
          </div>
          <button
            onClick={logout}
            className="w-full flex items-center gap-2 px-3 py-2 text-sm text-slate-500 hover:text-red-500 rounded-lg hover:bg-slate-100 transition-colors"
          >
            <LogOut className="w-4 h-4" /> Sign out
          </button>
        </div>
      </aside>

      {/* Overlay for mobile sidebar */}
      {sidebarOpen && (
        <div className="fixed inset-0 z-20 bg-black/50 backdrop-blur-sm lg:hidden" onClick={() => setSidebarOpen(false)} />
      )}

      {/* Main content */}
      <div className="flex-1 flex flex-col min-w-0">
        {/* Top bar */}
        <header className="h-16 bg-white/90 backdrop-blur-xl border-b border-slate-200 flex items-center px-4 lg:px-6 shrink-0 sticky top-0 z-10">
          <button onClick={() => setSidebarOpen(true)} className="lg:hidden mr-3 text-slate-500 hover:text-slate-900" aria-label="Open sidebar">
            <Menu className="w-5 h-5" />
          </button>
          <div className="flex-1" />
          <NotificationBell />
          <span className="text-sm text-slate-500 hidden sm:block ml-3">
            {doctor?.clinic_name} · {doctor?.city}
          </span>
        </header>

        {/* Page content */}
        <main className="flex-1 p-4 lg:p-6 overflow-y-auto" role="main">
          {children}
        </main>
      </div>

      {/* AI Chat Assistant */}
      <AIChatWidget />
    </div>
  );
}
