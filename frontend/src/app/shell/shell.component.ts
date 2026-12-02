import { Component, ChangeDetectionStrategy, inject } from '@angular/core';
import { HopMainLayoutComponent, NavItem } from '@heretto/hop-ui';
import { PermissionsService } from '../core/services/permissions.service';

@Component({
  selector: 'app-shell',
  imports: [HopMainLayoutComponent],
  changeDetection: ChangeDetectionStrategy.Eager,
  template: `
    <hop-main-layout
      appTitle="Publishing Scheduler"
      [navItems]="navItems">
    </hop-main-layout>
  `,
})
export class ShellComponent {
  // Created after each sign-in, so a different user in the same tab gets their own permissions.
  private permissions = inject(PermissionsService);

  constructor() {
    this.permissions.refresh().subscribe();
  }

  navItems: NavItem[] = [
    { label: 'Dashboard', route: '/dashboard', icon: 'dashboard' },
    { label: 'Schedules', route: '/schedules', icon: 'event_repeat' },
    { label: 'Job History', route: '/jobs', icon: 'work_history' },
    { label: 'Credentials', route: '/credentials', icon: 'key' },
    { label: 'Settings', route: '/settings', icon: 'settings' },
  ];
}
