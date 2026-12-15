import React from 'react';
import { Link, useLocation } from 'react-router-dom';
import { Settings, FolderKanban, Star, Newspaper, ExternalLink } from 'lucide-react';
import { withBase, isEmbedMode, standaloneHref } from '../lib/base';

// The sticky top bar of the pages in the `.pa` look (home.css). Extra nav items go in as children.
const TopBar = ({ children }) => {
    const embed = isEmbedMode();
    const { pathname } = useLocation();
    return (
        <div className="pa-top">
            <div className="in">
                {!embed && <Link to="/" className="pa-brand">Paper Agent</Link>}
                <nav className="pa-nav">
                    {embed && (
                        <Link to="/" className={pathname === '/' ? 'active' : ''}>
                            <Newspaper size={14} />Digest
                        </Link>
                    )}
                    <a href={withBase('/picks')}><Star size={14} />Picks</a>
                    <Link to="/projects" className={pathname.startsWith('/projects') ? 'active' : ''}>
                        <FolderKanban size={14} />{embed ? 'Paper Projects' : 'Projects'}
                    </Link>
                    <Link to="/settings" className={pathname.startsWith('/settings') ? 'active' : ''}>
                        <Settings size={14} />Settings
                    </Link>
                    {children}
                    {embed && (
                        <a
                            href={standaloneHref()}
                            target="_blank"
                            rel="noreferrer"
                            className="pa-nav-popout"
                            title="Open standalone Paper Agent in a new tab"
                        >
                            <ExternalLink size={13} />Full page
                        </a>
                    )}
                </nav>
            </div>
        </div>
    );
};

export default TopBar;
